"""Restart-controller tests use only scratch launchers and fake processes/APIs."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from tests.runtime.test_runtime_promote import commit, git
from tests.runtime.test_windows_startup import TOKEN, fake_backend, powershell

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
pytestmark = [
    pytest.mark.skipif(os.name != "nt" or not shutil.which("powershell.exe"), reason="Windows PowerShell required"),
    pytest.mark.slow,
    pytest.mark.integration,
]


def helper_env():
    return {"AI_TEST_RESTART_HELPER": str(SCRIPTS / "agent_restart.ps1")}


@pytest.mark.parametrize("name", ["agent_restart.ps1", "restart_agent.ps1"])
def test_restart_scripts_parse_without_execution(name):
    result = powershell(r"""
$tokens = $null; $problems = $null
[Management.Automation.Language.Parser]::ParseFile($env:AI_TEST_SCRIPT, [ref]$tokens, [ref]$problems) | Out-Null
if ($problems.Count) { throw ($problems.Message -join '; ') }
""", env={"AI_TEST_SCRIPT": str(SCRIPTS / name)})
    assert result.returncode == 0, result.stderr


def test_batch_launcher_is_relative_and_preserves_the_exit_status():
    text = (ROOT / "restart_agent.bat").read_text(encoding="utf-8")
    assert '%~dp0scripts\\restart_agent.ps1' in text
    assert 'set "result=%ERRORLEVEL%"' in text
    assert 'exit /b %result%' in text
    assert "-Verb RunAs" not in text


def test_status_probe_authenticates_without_exporting_chat(tmp_path):
    payload = {"version": 1, "server_id": "a" * 32, "process_id": 321,
               "sequence": 7, "processing": False, "pending_count": 2, "closed": False}
    with fake_backend(200, payload) as (port, requests):
        helper = tmp_path / "probe.ps1"
        helper.write_text((SCRIPTS / "agent_restart.ps1").read_text(encoding="utf-8").replace(
            "http://127.0.0.1:8765", f"http://127.0.0.1:{port}",
        ), encoding="utf-8")
        result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
$status = Get-AgentRestartStatus
if ($status.Legacy -or $status.Processing -or $status.Sequence -ne 7 -or $status.PendingCount -ne 2) { throw 'Incorrect status' }
Write-Output 'status-verified'
""", env={"AI_TEST_RESTART_HELPER": str(helper), "AI_AGENT_TOKEN": TOKEN})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "status-verified"
    assert requests == [("/v1/maintenance", f"Bearer {TOKEN}")]
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize("status,payload", [(401, {}), (302, {}), (200, {"version": 1}),
                                             (200, {"padding": "x" * 70000})])
def test_bad_status_or_redirect_fails_closed_without_a_second_request(tmp_path, status, payload):
    with fake_backend(status, payload) as (port, requests):
        helper = tmp_path / "probe.ps1"
        helper.write_text((SCRIPTS / "agent_restart.ps1").read_text(encoding="utf-8").replace(
            "http://127.0.0.1:8765", f"http://127.0.0.1:{port}",
        ), encoding="utf-8")
        result = powershell(". $env:AI_TEST_RESTART_HELPER; Get-AgentRestartStatus | Out-Null",
                            env={"AI_TEST_RESTART_HELPER": str(helper), "AI_AGENT_TOKEN": TOKEN})
    assert result.returncode != 0
    assert len(requests) == 1
    assert TOKEN not in result.stdout + result.stderr


@pytest.mark.parametrize("legacy,answer,accepted", [
    (False, "RESTART", True), (False, "cancel", False),
    (True, "RESTART", False), (True, "LEGACY RESTART", True),
])
def test_confirmation_requires_explicit_legacy_acknowledgement(legacy, answer, accepted):
    result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
function Read-Host { param($Prompt) return $env:AI_TEST_ANSWER }
$status = [pscustomobject]@{ Legacy = ($env:AI_TEST_LEGACY -eq 'yes'); Processing = $false; PendingCount = 3; Closed = $false }
$actual = Confirm-AgentRestart -Status $status
if ($actual -ne ($env:AI_TEST_ACCEPTED -eq 'yes')) { throw 'Wrong confirmation result' }
""", env=dict(helper_env(), AI_TEST_LEGACY="yes" if legacy else "no", AI_TEST_ANSWER=answer,
              AI_TEST_ACCEPTED="yes" if accepted else "no"))
    assert result.returncode == 0, result.stderr
    assert "live model context and pending proposals" in result.stdout


def test_drain_binds_the_reviewed_epoch_sequence_and_inspected_pid():
    result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
function Assert-AgentRestartTargetCurrent { param($Target,$Port) if ($Port -ne 8765) { throw 'Wrong port' } }
function Invoke-AgentRestartHttp {
    param($Path,$Method,$Body)
    if ($Path -ne '/v1/maintenance/drain' -or $Method -ne 'POST' -or $Body.server_id -ne ('a'*32) -or $Body.sequence -ne 7) { throw 'Wrong drain request' }
    return [pscustomobject]@{ Data = [pscustomobject]@{ server_id = ('a'*32); closed = $true } }
}
$status = [pscustomobject]@{ Legacy = $false; Processing = $false; ProcessId = 321; ServerId = ('a'*32); Sequence = 7 }
$target = [pscustomobject]@{ Process = [pscustomobject]@{ Id = 321 } }
Enter-AgentRestartDrain -Status $status -Target $target
$status.ProcessId = 999
try { Enter-AgentRestartDrain -Status $status -Target $target; throw 'Wrong PID accepted' }
catch { if ($_.Exception.Message -notlike '*PID differs*') { throw } }
Write-Output 'drain-verified'
""", env=helper_env())
    assert result.returncode == 0, result.stderr


def test_legacy_status_is_private_and_rechecked_after_confirmation():
    result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
$script:reads = 0
function Invoke-AgentRestartHttp {
    param($Path,$MaxChars)
    if ($Path -eq '/v1/maintenance') { return [pscustomobject]@{ Status = 404; Data = $null } }
    $script:reads++
    return [pscustomobject]@{ Status = 200; Data = [pscustomobject]@{
        version = 1; server_id = ('a'*32); pending = @()
        snapshot = [pscustomobject]@{ sequence = $script:reads; closed = $false; run = $null; messages = @('PRIVATE_CHAT_SENTINEL') }
    } }
}
function Assert-AgentRestartTargetCurrent { param($Target,$Port) }
$status = Get-AgentRestartStatus
if (-not $status.Legacy -or $status.Sequence -ne 1) { throw 'Legacy status not read' }
try { Enter-AgentRestartDrain -Status $status -Target ([pscustomobject]@{}); throw 'Changed legacy state accepted' }
catch { if ($_.Exception.Message -notlike '*changed after confirmation*') { throw } }
Write-Output 'legacy-rechecked'
""", env=helper_env())
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "legacy-rechecked"
    assert "PRIVATE_CHAT_SENTINEL" not in result.stdout + result.stderr


@pytest.mark.parametrize("kind", ["backend", "textual"])
@pytest.mark.parametrize("mode", ["valid-shim", "foreign-project", "wrong-parent"])
def test_listener_selection_supports_venv_redirectors_but_rejects_other_processes(tmp_path, kind, mode):
    result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
$python = Join-Path $env:AI_TEST_PROJECT '.venv\Scripts\python.exe'
$textual = Join-Path $env:AI_TEST_PROJECT '.venv\Scripts\textual.exe'
$command = '"' + $python + '" -m runtime.server'
if ($env:AI_TEST_KIND -eq 'textual') { $command = '"' + $python + '" "' + $textual + '" serve -h 127.0.0.1 -p 8000 --dev main_textual.py' }
if ($env:AI_TEST_MODE -eq 'foreign-project') { $command = $command.Replace($env:AI_TEST_PROJECT, 'C:\another-project') }
$script:record = [pscustomobject]@{ ProcessId = 321; ParentProcessId = 320; CommandLine = $command; ExecutablePath = 'C:\Python\python.exe'; CreationDate = (Get-Date) }
$script:parent = [pscustomobject]@{ ProcessId = 320; CommandLine = $command; ExecutablePath = $python; CreationDate = (Get-Date).AddSeconds(-1) }
if ($env:AI_TEST_MODE -eq 'wrong-parent') { $script:parent.ExecutablePath = 'C:\unrelated\python.exe' }
function Get-AgentRestartPortOwner { param($Port) return 321 }
function Get-CimInstance { param($ClassName,$Filter) if ($Filter -eq 'ProcessId = 321') { return $script:record }; return $script:parent }
function Open-AgentRestartProcess { param($Record) return [pscustomobject]@{ Id = $Record.ProcessId } }
$target = Get-AgentRestartTarget -Project $env:AI_TEST_PROJECT -Port 8765 -Kind $env:AI_TEST_KIND
if ($target.Process.Id -ne 321) { throw 'Wrong target' }
""", env=dict(helper_env(), AI_TEST_PROJECT=str(tmp_path / "project with spaces"), AI_TEST_KIND=kind, AI_TEST_MODE=mode))
    if mode == "valid-shim":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "will not be stopped" in result.stderr or "refusing restart" in result.stderr


@pytest.mark.parametrize("mode", [
    "success", "busy", "cancel", "drain-failed", "check-only",
    "noninteractive", "noninteractive-busy", "noninteractive-legacy",
    "noninteractive-legacy-closed", "noninteractive-check-only",
    "promote-clone", "promote-worktree", "promote-dirty", "promote-late-drift", "promote-ignored-collision",
    "promote-start-failed",
])
def test_controller_never_touches_live_stack_and_stops_only_after_confirmation_and_drain(tmp_path, mode):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    entry = scripts / "restart_agent.ps1"
    entry.write_text((SCRIPTS / "restart_agent.ps1").read_text(encoding="utf-8"), encoding="utf-8")
    for name in ("start_backend.ps1", "start_textual.ps1"):
        (scripts / name).write_text("throw 'A real launcher must never be called by this test'", encoding="utf-8")
    (scripts / "agent_startup.ps1").write_text(
        "function Initialize-AgentStartupEnvironment { param($Project) }\n"
        f"function Get-AgentStartupMutexName {{ param($Project,$Purpose) return 'Local\\restart-test-{uuid4().hex}' }}\n",
        encoding="utf-8",
    )
    helpers = (SCRIPTS / "agent_restart.ps1").read_text(encoding="utf-8")
    (scripts / "agent_restart.ps1").write_text(helpers + r"""
function Trace { param($Text) Add-Content -LiteralPath $env:AI_TEST_TRACE -Value $Text }
function FakeProcess {
    param($Number)
    $value = [pscustomobject]@{ Id = $Number }
    $value | Add-Member ScriptMethod Dispose { Trace "dispose:$($this.Id)" }
    return $value
}
$script:mockBackend = [pscustomobject]@{ Process = (FakeProcess 501) }
$script:mockTextual = [pscustomobject]@{ Process = (FakeProcess 502) }
$script:reads = 0
function Get-AgentRestartTarget { param($Project,$Port,$Kind) if ($Kind -eq 'backend') { return $script:mockBackend }; return $script:mockTextual }
function Get-AgentRestartStatus {
    $script:reads++
    $epoch = 'a'*32
    if ($script:reads -gt 1) { $epoch = 'b'*32 }
    return [pscustomobject]@{
        Legacy = ($env:AI_TEST_MODE -like 'noninteractive-legacy*' -and $script:reads -eq 1)
        Durable = $true; ServerId = $epoch; ProcessId = 501; Sequence = 7; PendingCount = 2
        Processing = ($env:AI_TEST_MODE -like '*busy')
        Closed = ($env:AI_TEST_MODE -eq 'noninteractive-legacy-closed')
    }
}
function Confirm-AgentRestart { param($Status) Trace 'confirm'; return ($env:AI_TEST_MODE -ne 'cancel') }
function Get-AgentRestartTree { param($Target) return @($Target.Process) }
function Assert-AgentRestartTargetCurrent { param($Target,$Port) Trace "verify:$Port" }
function Enter-AgentRestartDrain {
    param($Status,$Target)
    Trace 'drain'
    Assert-TestNotPromoted
    if ($env:AI_TEST_MODE -eq 'drain-failed') { throw "Simulated drain refusal: $env:AI_AGENT_TOKEN" }
}
function Stop-AgentRestartProcesses { param($Processes) foreach ($process in $Processes) { Trace "stop:$($process.Id)" } }
function Assert-TestNotPromoted {
    if (-not $env:AI_TEST_BASE) { return }
    $head = git rev-parse HEAD
    if ($head -ne $env:AI_TEST_BASE) { throw 'HEAD changed before both processes stopped' }
    if ($env:AI_TEST_MODE -eq 'promote-clone') {
        git rev-parse --verify --quiet ($env:AI_TEST_CANDIDATE + '^{commit}') | Out-Null
        if ($LASTEXITCODE -ne 1) { throw 'Unexpected candidate object before both processes stopped' }
    }
}
function Wait-AgentRestartBackendReleased {
    param($Project)
    Trace 'released'
    Assert-TestNotPromoted
    if ($env:AI_TEST_MODE -eq 'promote-late-drift') { New-Item 'late-drift.txt' -ItemType File | Out-Null }
}
function Start-AgentRestartLauncher {
    param($Project,$Name,$Script)
    Trace "start:$Name"
    if ($env:AI_TEST_BASE) {
        if ((git rev-parse HEAD) -ne $env:AI_TEST_CANDIDATE) { throw 'Started without promoted HEAD' }
        if ((Test-Path 'logs/runtime-reload.generation') -ne ($Name -eq 'textual')) { throw 'Generation marker out of order' }
    }
}
function Wait-AgentBackendReady {
    param($TimeoutSeconds)
    Trace 'ready:backend'
    if ($env:AI_TEST_MODE -eq 'promote-start-failed') { throw 'Simulated backend startup failure' }
}
function Get-AgentRestartPortOwner { param($Port) return $null }
function Wait-AgentRestartTextualReady { Trace 'ready:textual' }
""", encoding="utf-8")
    trace = tmp_path / "trace.txt"
    script = "& $env:AI_TEST_ENTRY"
    if mode.startswith("noninteractive"):
        script += " -NonInteractive"
    if mode.endswith("check-only"):
        script += " -CheckOnly"
    env = {"AI_TEST_ENTRY": str(entry), "AI_TEST_TRACE": str(trace), "AI_TEST_MODE": mode, "AI_AGENT_TOKEN": TOKEN}
    if mode.startswith("promote-"):
        live = tmp_path
        source = tmp_path / "dev checkout"
        git(live, "init", "-b", "main")
        # Keep all files under tmp_path without making the nested fixture clone
        # or controller output a change in the installation's tracked tree.
        (live / ".gitignore").write_text("/logs/\n/trace.txt\n/dev checkout/\n/local-settings.txt\n", encoding="utf-8")
        base = commit(live, "Controller fixture")
        if mode == "promote-worktree":
            git(live, "worktree", "add", "-b", "candidate", str(source))
        else:
            git(live, "clone", "--no-local", str(live), str(source))
        (source / "promoted.txt").touch()
        if mode == "promote-ignored-collision":
            (live / "local-settings.txt").write_text("live settings", encoding="utf-8")
            (source / "local-settings.txt").write_text("candidate settings", encoding="utf-8")
            git(source, "add", "--force", "local-settings.txt")
        candidate = commit(source, "Candidate fixture")
        if mode == "promote-dirty":
            (source / "unexpected.txt").touch()
        env.update(AI_TEST_SOURCE=str(source), AI_TEST_BASE=base, AI_TEST_CANDIDATE=candidate)
        script += (" -NonInteractive -PromoteFromRepo $env:AI_TEST_SOURCE -TargetBranch main"
                   " -ExpectedBaseOid $env:AI_TEST_BASE -TargetCommitOid $env:AI_TEST_CANDIDATE")
    result = powershell(script, env=env, timeout=30)
    assert TOKEN not in result.stdout + result.stderr
    events = trace.read_text(encoding="utf-8").splitlines() if trace.exists() else []
    stops = [event for event in events if event.startswith("stop:")]
    starts = [event for event in events if event.startswith("start:")]
    if mode.startswith("promote-"):
        log = live / "logs" / "runtime-promotions.log"
        marker = live / "logs" / "runtime-reload.generation"
        if mode in {"promote-dirty", "promote-late-drift"}:
            assert result.returncode != 0
            assert "Checkout is not clean" in result.stdout
            assert git(live, "rev-parse", "HEAD") == base
            assert not starts and not log.exists() and not marker.exists()
            assert ("drain" in events) == (mode == "promote-late-drift")
            assert stops == (["stop:502", "stop:501"] if mode == "promote-late-drift" else [])
        elif mode == "promote-ignored-collision":
            assert result.returncode != 0 and "Promotion git merge failed" in result.stdout
            assert git(live, "rev-parse", "HEAD") == base
            assert (live / "local-settings.txt").read_text(encoding="utf-8") == "live settings"
            assert stops == ["stop:502", "stop:501"] and not starts and not log.exists() and not marker.exists()
        else:
            assert git(live, "rev-parse", "HEAD") == candidate, result.stdout + result.stderr
            assert (live / "promoted.txt").exists()
            assert stops == ["stop:502", "stop:501"]
            assert events.index("drain") < events.index("stop:502") < events.index("released") < events.index("start:backend")
            record = json.loads(log.read_text(encoding="utf-8"))
            assert record["timestamp"] and record["previous_oid"] == base and record["promoted_oid"] == candidate
            assert Path(record["source_repo"]) == source
            assert f"reset --hard {base}" in record["rollback_command"] and "restart_agent.ps1" in record["rollback_command"]
            assert f"Previous main OID: {base}" in result.stdout and "reset --hard" in result.stdout
            if mode == "promote-start-failed":
                assert result.returncode != 0 and "Simulated backend startup failure" in result.stdout
                assert starts == ["start:backend"] and not marker.exists()
            else:
                assert result.returncode == 0, result.stderr + result.stdout
                assert starts == ["start:backend", "start:textual"] and marker.exists()
    elif mode in {"success", "noninteractive", "noninteractive-legacy-closed"}:
        assert result.returncode == 0, result.stderr + result.stdout
        assert stops == ["stop:502", "stop:501"]
        assert starts == ["start:backend", "start:textual"]
        assert events.index("drain") < events.index("stop:502")
        if mode == "success":
            assert events.index("confirm") < events.index("drain")
        else:
            assert "confirm" not in events
            assert "Non-interactive restart requested" in result.stdout
        assert events.index("ready:backend") < events.index("start:textual")
        assert "Caddy and Authelia were left untouched" in result.stdout
        gen_file = tmp_path / "logs" / "runtime-reload.generation"
        assert gen_file.exists()
        first_generation = gen_file.read_text(encoding="utf-8").strip()
        assert first_generation
        if mode == "noninteractive":
            second = powershell(script, env={
                "AI_TEST_ENTRY": str(entry), "AI_TEST_TRACE": str(trace), "AI_TEST_MODE": mode, "AI_AGENT_TOKEN": TOKEN,
            })
            assert second.returncode == 0, second.stderr + second.stdout
            second_generation = gen_file.read_text(encoding="utf-8").strip()
            assert second_generation and second_generation != first_generation
            assert not list((tmp_path / "logs").glob("*.tmp"))
    else:
        assert not stops and not starts
        if mode.endswith(("busy", "check-only", "legacy")):
            assert "confirm" not in events and "drain" not in events
        if mode == "cancel":
            assert "confirm" in events and "drain" not in events
        if mode == "drain-failed":
            assert "Simulated drain refusal: [redacted]" in result.stdout
        if mode == "noninteractive-legacy":
            assert "lacks atomic maintenance drain" in result.stdout
            assert "confirm interactively" in result.stdout
        if mode.endswith("check-only"):
            assert "Check only: no processes were stopped or started" in result.stdout
        failed = mode in {"busy", "drain-failed", "noninteractive-busy", "noninteractive-legacy"}
        assert result.returncode == int(failed)


def test_textual_tree_skips_the_restart_controller_and_its_subtree():
    result = powershell(r"""
. $env:AI_TEST_RESTART_HELPER
$now = Get-Date
$target = [pscustomobject]@{
    Process = [pscustomobject]@{ Id = -101 }
    Record = [pscustomobject]@{ ProcessId = -101; CreationDate = $now }
}
function Get-CimInstance {
    param($ClassName, $ErrorAction)
    return @(
        [pscustomobject]@{ ProcessId = -102; ParentProcessId = -101; CreationDate = $now }
        [pscustomobject]@{ ProcessId = $PID; ParentProcessId = -102; CreationDate = $now }
        [pscustomobject]@{ ProcessId = -103; ParentProcessId = $PID; CreationDate = $now }
        [pscustomobject]@{ ProcessId = -104; ParentProcessId = -102; CreationDate = $now }
        [pscustomobject]@{ ProcessId = -105; ParentProcessId = -102; CreationDate = $now.AddHours(-2) }
    )
}
function Open-AgentRestartProcess {
    param($Record)
    if ($Record.ProcessId -in @($PID, -103, -105)) { throw 'Controller, its child, or PID-reused process was opened' }
    return [pscustomobject]@{ Id = $Record.ProcessId }
}
$tree = @(Get-AgentRestartTree -Target $target)
if (($tree.Id -join ',') -ne '-101,-102,-104') { throw 'Wrong Textual process tree' }
""", env=helper_env())
    assert result.returncode == 0, result.stderr + result.stdout
