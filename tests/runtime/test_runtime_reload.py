"""Exercise UI dispatch and Windows launcher integration without real processes."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from textual.widgets import Input

from adapters.textual import app as textual_app
from runtime.events import RunInfo
from runtime.reload import (
    RuntimeReloadError,
    check_reload_preflight,
    is_loopback_url,
    project_root,
    run_reload_check,
    trigger_runtime_reload,
)
from runtime.remote import RemoteRuntimeClient
from runtime.tool_profiles import AgentProfile, profile_tool_names
from tests.runtime_helpers import make_runtime

TOKEN = "offline-test-token-" + "x" * 32
LAUNCHERS = ("restart_agent.ps1", "start_backend.ps1", "start_textual.ps1")


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765", "HTTPS://LOCALHOST", "https://[::1]:443", "http://[::1]", "http://localhost",
])
def test_loopback_url_accepts_only_bare_http_origins(url):
    assert is_loopback_url(url)


@pytest.mark.parametrize("url", [
    "", "localhost:8765", "https://example.com", "http://127.0.0.2", "http://localhost.example.com",
    "http://localhost.", "ftp://localhost", "http://localhost/", "http://localhost/foo",
    "http://localhost?", "https://localhost?x=y", "http://localhost#", "https://localhost#x",
    "http://@localhost", "http://user:pass@localhost", "http://localhost@other.com",
    "http://localhost:bad", "http://localhost:65536", "http://localhost:", "http://[::1",
    "http://::1", "http://[::1]invalid", " http://localhost", "http://local\nhost", "http://localhost\\foo",
])
def test_loopback_url_rejects_remote_or_invalid_origins(url):
    assert not is_loopback_url(url)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "project with spaces"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in LAUNCHERS:
        (scripts / name).touch()
    return root.resolve()


@pytest.fixture
def remote():
    return RemoteRuntimeClient("http://127.0.0.1:8765", TOKEN)


def test_project_root_ignores_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert project_root() == Path(__file__).resolve().parents[2]


def test_preflight_rejects_non_windows(remote, root):
    with pytest.raises(RuntimeReloadError, match="only on Windows"):
        check_reload_preflight(remote, root=root, platform_name="posix")


def test_preflight_rejects_in_process_runtime(tmp_path, root):
    local, _ = make_runtime(tmp_path)
    try:
        with pytest.raises(RuntimeReloadError, match=r"in-process.*\\quit"):
            check_reload_preflight(local, root=root, platform_name="nt")
    finally:
        local.close()


def test_preflight_rejects_non_loopback_runtime(root):
    remote = RemoteRuntimeClient("https://example.com", TOKEN)
    with pytest.raises(RuntimeReloadError, match="requires a loopback"):
        check_reload_preflight(remote, root=root, platform_name="nt")


def test_preflight_rejects_busy_snapshot(remote, root, monkeypatch):
    busy = replace(remote.snapshot(), run=RunInfo("running-id", "prompt"))
    monkeypatch.setattr(remote, "snapshot", lambda: busy)
    with pytest.raises(RuntimeReloadError, match="agent is working"):
        check_reload_preflight(remote, root=root, platform_name="nt")


@pytest.mark.parametrize("script", LAUNCHERS)
def test_preflight_requires_all_launcher_files(remote, root, script):
    (root / "scripts" / script).unlink()
    (root / "scripts" / script).mkdir()  # A directory is not a launcher.
    with pytest.raises(RuntimeReloadError, match=re.escape(f"scripts/{script}")):
        check_reload_preflight(remote, root=root, platform_name="nt")


def test_preflight_returns_the_project_root(remote, root, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert check_reload_preflight(remote, root=Path(root.name), platform_name="nt") == root


@pytest.fixture
def smoke_runner():
    return Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))


@pytest.mark.parametrize("has_venv", [True, False])
def test_import_smoke_check_precedes_powershell(remote, root, monkeypatch, smoke_runner, has_venv):
    venv = root / ".venv" / "Scripts" / "python.exe"
    if has_venv:
        venv.parent.mkdir(parents=True)
        venv.touch()
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "run", smoke_runner)

    def powershell(*args, **kwargs):
        smoke_runner.assert_called_once_with(
            [str(venv) if has_venv else sys.executable, "-c", "import runtime.server, adapters.textual.app"],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
            timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return subprocess.CompletedProcess([], 0, "Preflight passed.", "")

    runner = Mock(side_effect=powershell)
    assert run_reload_check(remote, root=root, platform_name="nt", runner=runner) == "Preflight passed."
    runner.assert_called_once()


@pytest.mark.parametrize("times_out", [False, True])
def test_import_failure_aborts_before_powershell_or_spawn(remote, root, monkeypatch, times_out):
    monkeypatch.setenv("AI_AGENT_TOKEN", TOKEN)
    stdout = f"starting imports {TOKEN}"
    stderr = f"{TOKEN}\n{'x' * 4000}\nSyntaxError: invalid syntax"
    if times_out:
        smoke_runner = Mock(side_effect=subprocess.TimeoutExpired([], 15, stdout.encode(), stderr.encode()))
    else:
        smoke_runner = Mock(return_value=subprocess.CompletedProcess([], 1, stdout, stderr))
    runner, spawner = Mock(), Mock()
    with pytest.raises(RuntimeReloadError, match="Python import smoke check") as error:
        trigger_runtime_reload(remote, root=root, platform_name="nt", runner=runner, spawner=spawner,
                               smoke_runner=smoke_runner)
    message = str(error.value)
    assert ("timed out after 15 seconds" if times_out else "exit 1") in message
    assert "SyntaxError: invalid syntax" in message and "stdout: starting imports" in message
    assert "[truncated]" in message and len(message) < 2000
    assert TOKEN not in message and message.count("[redacted]") == 2
    runner.assert_not_called()
    spawner.assert_not_called()
    assert not (root / "logs").exists()


def test_run_reload_check_uses_hidden_powershell_and_redacts_output(remote, root, monkeypatch, smoke_runner):
    monkeypatch.setenv("AI_AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, f" Verified {TOKEN} \r\n", ""))
    assert run_reload_check(remote, root=root, platform_name="nt", runner=runner, smoke_runner=smoke_runner) == "Verified [redacted]"
    runner.assert_called_once_with(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(root / "scripts" / "restart_agent.ps1"), "-CheckOnly"],
        cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        timeout=25, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def test_run_reload_check_reports_nonzero_exit_and_redacts_both_streams(remote, root, monkeypatch, smoke_runner):
    monkeypatch.setenv("AI_AGENT_TOKEN", TOKEN)
    runner = Mock(return_value=subprocess.CompletedProcess([], 1, f"Restart stopped: port occupied {TOKEN}", TOKEN))
    with pytest.raises(RuntimeReloadError, match=r"exit 1[\s\S]*port occupied") as error:
        run_reload_check(remote, root=root, platform_name="nt", runner=runner, smoke_runner=smoke_runner)
    assert TOKEN not in str(error.value)
    assert str(error.value).count("[redacted]") == 2


@pytest.mark.parametrize(("failure", "message"), [
    (subprocess.TimeoutExpired([], 25, output=TOKEN), "timed out after 25 seconds"),
    (FileNotFoundError(f"PowerShell not found: {TOKEN}"), "Cannot run the PowerShell reload check"),
])
def test_run_reload_check_reports_launch_errors(remote, root, monkeypatch, failure, message, smoke_runner):
    monkeypatch.setenv("AI_AGENT_TOKEN", TOKEN)
    with pytest.raises(RuntimeReloadError, match=message) as error:
        run_reload_check(remote, root=root, platform_name="nt", runner=Mock(side_effect=failure),
                         smoke_runner=smoke_runner)
    assert TOKEN not in str(error.value)


def test_trigger_does_not_spawn_or_create_logs_if_check_fails(remote, root, smoke_runner):
    runner = Mock(return_value=subprocess.CompletedProcess([], 1, "Another local restart is already in progress.", ""))
    spawner = Mock()
    with pytest.raises(RuntimeReloadError, match="already in progress"):
        trigger_runtime_reload(remote, root=root, platform_name="nt", runner=runner, spawner=spawner,
                               smoke_runner=smoke_runner)
    assert runner.call_args.args[0][-1] == "-CheckOnly"
    spawner.assert_not_called()
    assert not (root / "logs").exists()


def test_trigger_checks_then_spawns_with_hidden_flags_and_log_files(remote, root, monkeypatch, smoke_runner):
    monkeypatch.setenv("AI_AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, "Backend verified.", ""))

    def spawn(command, *, stdout, stderr, **kwargs):
        runner.assert_called_once()
        check_command = runner.call_args.args[0]
        assert command == [*check_command[:-1], "-NonInteractive"]
        assert check_command[-1] == "-CheckOnly"
        assert TOKEN not in " ".join(command)
        assert kwargs == {
            "cwd": root, "stdin": subprocess.DEVNULL, "close_fds": True,
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
        stdout.write(b"out")
        stderr.write(b"err")

    spawner = Mock(side_effect=spawn)
    message = trigger_runtime_reload(remote, root=root, platform_name="nt", runner=runner, spawner=spawner,
                               smoke_runner=smoke_runner)
    spawner.assert_called_once()
    for stream, extension, content in (("stdout", "out", b"out"), ("stderr", "err", b"err")):
        handle = spawner.call_args.kwargs[stream]
        assert handle.closed
        log = Path(handle.name)
        assert log.parent == root / "logs"
        assert re.fullmatch(rf"runtime-reload-\d{{8}}-\d{{6}}-{os.getpid()}\.{extension}\.log", log.name)
        assert log.read_bytes() == content
        assert str(log) in message
    assert "Preflight: Backend verified." in message
    assert "Refresh your browser" in message


def test_trigger_reports_spawn_error_and_closes_log_handles(remote, root, smoke_runner):
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, "Backend verified.", ""))
    spawner = Mock(side_effect=PermissionError("spawn refused"))
    with pytest.raises(RuntimeReloadError, match="spawn refused"):
        trigger_runtime_reload(remote, root=root, platform_name="nt", runner=runner, spawner=spawner,
                               smoke_runner=smoke_runner)
    assert spawner.call_args.kwargs["stdout"].closed
    assert spawner.call_args.kwargs["stderr"].closed


def test_reload_is_not_a_head_tool():
    assert {"reload_runtime", "trigger_runtime_reload", "run_reload_check", "prepare_restart", "restart_runtime"}.isdisjoint(
        profile_tool_names(AgentProfile.HEAD),
    )


def test_textual_reload_help_usage_and_busy_refusal(tmp_path, monkeypatch):
    local, _ = make_runtime(tmp_path)
    app = textual_app.AgentTextualApp(runtime=local)
    worker = Mock()
    monkeypatch.setattr(app, "_reload_runtime_worker", worker)

    async def run_test():
        async with app.run_test() as pilot:
            field = app.query_one("#input", Input)
            assert "\\reload_runtime" in app.INPUT_COMMANDS
            field.value = "\\help"
            await pilot.press("enter")
            assert "\\reload_runtime:" in app._messages[-1][1]
            assert "\\reload_runtime --check:" in app._messages[-1][1]
            field.value = "\\reload_runtime --check --extra"
            await pilot.press("enter")
            assert app._messages[-1] == ("System", "Usage: \\reload_runtime [--check]")
            app._set_processing(True)
            field.value = "\\reload_runtime --check"
            await pilot.press("enter")
            assert "while the agent is working" in app._messages[-1][1]
            worker.assert_not_called()

    try:
        asyncio.run(run_test())
    finally:
        local.close()


@pytest.mark.parametrize(("command", "function", "fails"), [
    ("\\reload_runtime --check", "run_reload_check", False),
    ("\\reload_runtime", "trigger_runtime_reload", False),
    ("\\reload_runtime", "trigger_runtime_reload", True),
])
def test_textual_reload_worker_posts_results_and_refuses_duplicates(tmp_path, monkeypatch, command, function, fails):
    local, _ = make_runtime(tmp_path)
    app = textual_app.AgentTextualApp(runtime=local)
    ui_thread = get_ident()
    started, release = Event(), Event()

    def launch(runtime):
        assert runtime is local
        assert get_ident() != ui_thread
        started.set()
        assert release.wait(timeout=5)
        if fails:
            raise RuntimeReloadError("Reload refused by preflight.")
        return "Reload worker done."

    launcher = Mock(side_effect=launch)
    monkeypatch.setattr(textual_app, function, launcher)

    async def run_test():
        async with app.run_test():
            app._handle_command(command)
            try:
                assert await asyncio.to_thread(started.wait, 5)
                assert app._reloading_runtime
                app._handle_command("\\reload_runtime")
                assert "already in progress" in app._messages[-1][1]
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert not app._reloading_runtime
            expected = ("Error", "Reload refused by preflight.") if fails else ("System", "Reload worker done.")
            assert app._messages[-1] == expected
            launcher.assert_called_once_with(local)

    try:
        asyncio.run(run_test())
    finally:
        local.close()
