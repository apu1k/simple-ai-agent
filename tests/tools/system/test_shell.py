import os
import subprocess

import pytest

from core.tool_registry import registry
from llm.schema import tool_spec_to_openai_function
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
