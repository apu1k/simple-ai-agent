import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.secret_env import scrub_environment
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


@pytest.mark.parametrize("secrets", [
    dict.fromkeys((
        "AI_AGENT_TOKEN", "OpenAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_AI_STUDIO_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS", "OPENROUTER_API_KEY", "XAI_API_KEY",
        "DEEPSEEK_API_KEY", "MISTRAL_API_KEY", "QDRANT_API_KEY", "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "OPENAI_PERSONAL_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY", "LOCAL_OPENAI_API_KEY",
    ), "opaque-dummy"),
    dict.fromkeys((
        "CUSTOM_API_KEY", "legacy_api_secret", "SERVICE_API_TOKEN", "MY_ACCESS_TOKEN",
        "USER_AUTH_TOKEN", "MY_REFRESH_TOKEN", "SERVICE_TOKEN", "MY_SECRET",
        "my_Secret_Key", "DEPLOY_PRIVATE_KEY", "DB_PASSWORD", "DB_PASSWD",
        "MY_CREDENTIAL", "MY_CREDENTIALS",
    ), "opaque-dummy"),
    {
        "FIXTURE_ALIAS_1": "sk-ant-dummy",
        "FIXTURE_ALIAS_2": "  SK-PrOj-dummy",
        "FIXTURE_ALIAS_3": "sk-or-dummy",
        "FIXTURE_ALIAS_4": "aIzAdummy",
        "FIXTURE_ALIAS_5": "GhP_dummy",
        "FIXTURE_ALIAS_6": "github_pat_dummy",
    },
], ids=["known-names", "secret-suffixes", "secret-value-prefixes"])
def test_shell_scrubs_inherited_credentials(tmp_path, monkeypatch, secrets):
    benign = {
        "PATH": os.environ["PATH"],
        "VIRTUAL_ENV": str(tmp_path / "test-venv"),
        "TOKENIZERS_PARALLELISM": "false",
        "CONTEXT_COMPACTION_TRIGGER_TOKENS": "10000",
        "CARGO_HOME": str(tmp_path / "cargo"),
        "RUSTUP_HOME": str(tmp_path / "rustup"),
        "CARGO_TARGET_DIR": str(tmp_path / "target"),
        "GIT_OPTIONAL_LOCKS": "0",
        "CUSTOM_BUILD_LABEL": "release-sk-ant-example",
    }
    for name, value in (benign | secrets).items():
        monkeypatch.setenv(name, value)

    script = (
        "import json, os; "
        f"assert not any(name in os.environ for name in {list(secrets)!r}); "
        f"print(json.dumps({{name: os.environ.get(name) for name in {list(benign)!r}}}))"
    )
    out = run_shell_command(_State(tmp_path), "python", args=["-c", script], timeout=5)

    assert all(os.environ[name] == value for name, value in secrets.items())
    assert "Return code: 0" in out, out
    assert json.loads(out.split("Output:\n", 1)[1]) == benign


def test_scrub_environment_preserves_benign_spelling_and_values():
    env = {"Mixed_Case": " unchanged ", "HOME": "/home/fixture", "custom_password": "dummy"}

    assert scrub_environment(env) == {"Mixed_Case": " unchanged ", "HOME": "/home/fixture"}
    assert env["custom_password"] == "dummy"


def test_conftest_scrubs_credentials_before_collection(tmp_path):
    test_file = tmp_path / "test_env_isolation.py"
    test_file.write_text(
        '''import os
import subprocess
import sys

assert all(name not in os.environ for name in (
    "AI_AGENT_TOKEN", "OPENAI_API_KEY", "anthropic_auth_token", "CUSTOM_PASSWORD", "FIXTURE_ALIAS",
))
assert os.environ["FIXTURE_SETTING"] == "preserved"
assert os.environ["PYTHON_DOTENV_DISABLED"] == "1"


def test_can_explicitly_use_dummy_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-provider-key")
    subprocess.run(
        [sys.executable, "-c", (
            "import os; assert os.environ['OPENAI_API_KEY'] == 'test-provider-key'; "
            "assert os.environ['AI_AGENT_TOKEN'] == 'test-agent-token'"
        )],
        env={**os.environ, "AI_AGENT_TOKEN": "test-agent-token"},
        check=True,
        timeout=5,
    )
''',
        encoding="utf-8",
    )
    env = os.environ | {
        "AI_AGENT_TOKEN": "simulated-host-agent-token",
        "OPENAI_API_KEY": "simulated-host-api-key",
        "anthropic_auth_token": "simulated-host-auth-token",
        "CUSTOM_PASSWORD": "simulated-host-password",
        "FIXTURE_ALIAS": "ghp_dummy",
        "FIXTURE_SETTING": "preserved",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
    }
    # Load the real root conftest once, as a plugin for the temporary test file.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "conftest", "--noconftest", str(test_file)],
        cwd=Path(__file__).resolve().parents[3],
        env=env, capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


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
