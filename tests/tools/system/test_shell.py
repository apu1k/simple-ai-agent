import os
import subprocess
from types import SimpleNamespace

import pytest

from core.tool_registry import registry
from llm.schema import tool_spec_to_openai_function
from tools.system import shell
from tools.system.shell import run_shell_command


class _State:
    def __init__(self, cwd):
        self.cwd = cwd


def test_shell_native_schema_uses_array_args_and_integer_timeout():
    spec = registry.get("run_shell_command")
    assert spec is not None
    tool = tool_spec_to_openai_function(spec)
    properties = tool["function"]["parameters"]["properties"]

    assert properties["args"]["type"] == "array"
    assert properties["args"]["items"] == {"type": "string"}
    assert properties["timeout"]["type"] == "integer"
    assert properties["timeout"]["default"] == 30
    assert properties["timeout"]["maximum"] == 120
    assert "1-120 seconds" in spec.description


def test_shell_rejects_empty_command(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "   ")
    assert out == "Error: 'command' must be a non-empty string."


def test_shell_rejects_plain_string_args(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args="-V")
    assert out == "Error: 'args' must be a list of strings or a JSON-encoded list of strings."


def test_shell_rejects_non_string_arg_item(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args=["-V", 1])
    assert out == "Error: 'args' must be a list of strings or a JSON-encoded list of strings."


def test_shell_accepts_json_encoded_list_args(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args='["-V"]', timeout=5)
    assert "Command: python -V" in out
    assert "Return code: 0" in out


def test_shell_rejects_json_encoded_non_list_args(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args='"-V"')
    assert out == "Error: 'args' must be a list of strings or a JSON-encoded list of strings."


def test_shell_rejects_json_encoded_list_with_non_string_item(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args='["-V", 1]')
    assert out == "Error: 'args' must be a list of strings or a JSON-encoded list of strings."


def test_shell_rejects_non_whitelisted_command(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "not_a_real_allowed_cmd")
    assert out.startswith("Error: Command 'not_a_real_allowed_cmd' not whitelisted.")


def test_shell_git_requires_subcommand(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "git", args=[])
    assert out.startswith("Error: Command 'git' requires a subcommand.")


def test_shell_git_rejects_subcommand(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "git", args=["clone"])
    assert out.startswith("Error: Subcommand 'clone' not allowed for 'git'.")


@pytest.mark.parametrize("timeout", [0, 121])
def test_shell_rejects_invalid_timeout(tmp_path, timeout):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args=["-V"], timeout=timeout)
    assert out == "Error: Timeout must be between 1 and 120 seconds."


def test_shell_accepts_timeout_as_string_int(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args=["-V"], timeout="5")
    assert "Command: python -V" in out
    assert "Return code: 0" in out


def test_shell_handles_missing_executable(tmp_path, monkeypatch):
    state = _State(tmp_path)

    monkeypatch.setattr("tools.system.shell.shutil.which", lambda _: None)
    out = run_shell_command(state, "python", args=["-V"])
    assert out == "Error: Command 'python' not found in PATH."


def test_shell_success_python_version(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "python", args=["-V"], timeout=5)
    assert "Command: python -V" in out
    assert "Return code: 0" in out


def test_shell_truncates_large_output(tmp_path):
    state = _State(tmp_path)

    py = "import sys; sys.stdout.write('a'*60000)"
    out = run_shell_command(state, "python", args=["-c", py], timeout=5)

    assert "Return code: 0" in out
    assert "Raw size:" in out
    assert "Returned size:" in out
    assert "[Output truncated: exceeded 50KB limit.]" in out


def test_shell_uses_state_cwd(tmp_path):
    state = _State(tmp_path)

    py = "import os; print(os.getcwd())"
    out = run_shell_command(state, "python", args=["-c", py], timeout=5)

    assert "Return code: 0" in out
    assert str(tmp_path) in out


def test_shell_windows_no_echo_in_whitelist_if_nt(tmp_path):
    state = _State(tmp_path)
    out = run_shell_command(state, "echo", args=["hi"])
    if os.name == "nt":
        assert out.startswith("Error: Command 'echo' not whitelisted.")
    else:
        # On non-Windows, echo is allowed in whitelist.
        assert "Command: echo hi" in out


@pytest.mark.parametrize("command,args", [
    ("rg", ["--version"]),
    ("git", ["rev-parse", "HEAD"]),
    ("git", ["ls-files"]),
    ("git", ["grep", "needle"]),
    ("git", ["merge-base", "HEAD", "main"]),
])
def test_shell_allows_new_read_commands_at_timeout_limit(tmp_path, monkeypatch, command, args):
    monkeypatch.setattr("tools.system.shell.shutil.which", lambda name: name)

    def fake_run(argv, *, shell, timeout, **kwargs):
        expected_args = ["--no-pager", *args] if command == "git" else args
        assert argv == [command, *expected_args]
        assert shell is False
        assert timeout == 120
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setattr("tools.system.shell.subprocess.run", fake_run)
    result = run_shell_command(_State(tmp_path), command, args, timeout=120)
    assert "Return code: 0" in result
    assert result.endswith("ok")


@pytest.mark.parametrize("windows, command, filename", [
    (True, "python3", "python.exe"),
    (True, "pip3", "pip.exe"),
    (False, "python3", "python"),
    (False, "python", "python3"),
    (False, "pip", "pip"),
    (False, "pip3", "pip3"),
    (False, "pytest", "pytest"),
    (False, "ruff", "ruff"),
    (False, "mypy", "mypy"),
])
def test_shell_prefers_workspace_venv(tmp_path, monkeypatch, windows, command, filename):
    live = tmp_path / "live"
    workspace = live / "dev"
    cwd = workspace / "src"
    cwd.mkdir(parents=True)
    bindir = "Scripts" if windows else "bin"
    pathsep = ";" if windows else ":"
    venv = workspace / ".venv"
    local = venv / bindir / filename
    live_executable = live / ".venv" / bindir / filename
    for executable in (local, live_executable):
        executable.parent.mkdir(parents=True)
        executable.touch()
        executable.chmod(0o755)
    monkeypatch.setenv("VIRTUAL_ENV", str(live / ".venv"))
    monkeypatch.setenv("PATH", str(live_executable.parent))
    monkeypatch.setenv("PYTHONHOME", str(live))
    host_env = os.environ.copy()
    monkeypatch.setattr(shell, "os", SimpleNamespace(
        name="nt" if windows else "posix", pathsep=pathsep, environ=os.environ, access=os.access, X_OK=os.X_OK,
    ))
    monkeypatch.setattr(shell.shutil, "which", lambda _: str(live_executable))

    def fake_run(argv, *, cwd, env, **kwargs):
        assert argv == [str(local), "--version"]
        assert cwd == str(workspace / "src")
        assert env["VIRTUAL_ENV"] == str(venv)
        assert env["PATH"] == f"{local.parent}{pathsep}{host_env['PATH']}"
        assert "PYTHONHOME" not in env
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setattr(shell.subprocess, "run", fake_run)
    state = SimpleNamespace(cwd=cwd, workspace_root=workspace, installation_root=live)
    assert "Return code: 0" in run_shell_command(state, command, ["--version"])
    assert os.environ.copy() == host_env


@pytest.mark.parametrize("incomplete_venv", [False, True])
def test_shell_keeps_path_fallback_without_local_executable(tmp_path, monkeypatch, incomplete_venv):
    workspace = tmp_path / "dev"
    cwd = workspace / "src"
    cwd.mkdir(parents=True)
    bindir, name = ("Scripts", "ruff.exe") if os.name == "nt" else ("bin", "ruff")
    # A .venv above the workspace boundary is not a local candidate.
    outside = tmp_path / ".venv" / bindir / name
    outside.parent.mkdir(parents=True)
    outside.touch()
    outside.chmod(0o755)
    if incomplete_venv:
        (workspace / ".venv" / bindir).mkdir(parents=True)
    executable = tmp_path / "on-path" / name
    monkeypatch.setattr(shell.shutil, "which", lambda command: str(executable) if command == "ruff" else None)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    host_env = os.environ.copy()

    def fake_run(argv, *, env, **kwargs):
        assert argv == [str(executable)]
        assert "VIRTUAL_ENV" not in env and env.get("PATH") == host_env.get("PATH")
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setattr(shell.subprocess, "run", fake_run)
    assert "Return code: 0" in run_shell_command(SimpleNamespace(cwd=cwd, workspace_root=workspace), "ruff")
    assert os.environ.copy() == host_env


def test_shell_incomplete_dev_venv_skips_live_venv_on_path(tmp_path, monkeypatch):
    workspace = tmp_path / "dev"
    (workspace / ".venv").mkdir(parents=True)
    live = tmp_path / "live"
    live_venv = live / ".venv"
    bindir, name = ("Scripts", "ruff.exe") if os.name == "nt" else ("bin", "ruff")
    live_bin = live_venv / bindir
    global_bin = tmp_path / "global-bin"
    for directory in (live_bin, global_bin):
        directory.mkdir(parents=True)
        executable = directory / name
        executable.touch()
        executable.chmod(0o755)
    monkeypatch.setenv("VIRTUAL_ENV", str(live_venv))
    monkeypatch.setenv("PATH", os.pathsep.join((str(live_bin), str(global_bin))))
    host_env = os.environ.copy()

    def fake_run(argv, *, env, **kwargs):
        assert len(argv) == 1 and os.path.normcase(argv[0]) == os.path.normcase(str(global_bin / name))
        assert env["PATH"] == str(global_bin) and "VIRTUAL_ENV" not in env
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setattr(shell.subprocess, "run", fake_run)
    state = SimpleNamespace(cwd=workspace, workspace_root=workspace, installation_root=live)
    assert "Return code: 0" in run_shell_command(state, "ruff")
    assert os.environ.copy() == host_env
