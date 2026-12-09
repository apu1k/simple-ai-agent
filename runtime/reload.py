"""Launch the managed Windows restart controller from a human-operated UI."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from runtime.remote import RemoteRuntimeClient


class RuntimeReloadError(ValueError):
    pass


_RESTART_SCRIPT = Path("scripts/restart_agent.ps1")
_REQUIRED_SCRIPTS = (_RESTART_SCRIPT, Path("scripts/start_backend.ps1"), Path("scripts/start_textual.ps1"))


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def is_loopback_url(url: str) -> bool:
    # Match the original string: urlsplit normalizes some whitespace and loses
    # empty query/fragment delimiters, none of which belong in a bare origin.
    if not re.fullmatch(r"https?://(?:127\.0\.0\.1|\[::1\]|localhost)(?::[0-9]+)?", url, re.IGNORECASE | re.ASCII):
        return False
    try:
        _ = urlsplit(url).port  # Reject out-of-range ports.
    except ValueError:
        return False
    return True


def _project_path(root: Path | None) -> Path:
    try:
        return project_root() if root is None else root.resolve()
    except (OSError, RuntimeError) as error:
        raise RuntimeReloadError("Cannot resolve the project root. Check the local startup installation.") from error


def check_reload_preflight(
    runtime: object, *, root: Path | None = None, platform_name: str | None = None,
) -> Path:
    if (platform_name or os.name) != "nt":
        raise RuntimeReloadError("Runtime reload is available only on Windows with the managed startup stack.")
    if not isinstance(runtime, RemoteRuntimeClient):
        raise RuntimeReloadError("Cannot reload an in-process runtime. Use \\quit and relaunch the app.")
    if not is_loopback_url(runtime.url):
        raise RuntimeReloadError("Runtime reload requires a loopback backend URL. Restart from the backend's host instead.")
    if runtime.snapshot().processing:
        raise RuntimeReloadError("The agent is working. Finish the run before reloading the runtime.")
    root = _project_path(root)
    for script in _REQUIRED_SCRIPTS:
        try:
            present = (root / script).is_file()
        except OSError:
            present = False
        if not present:
            raise RuntimeReloadError(f"Missing or inaccessible launcher {script.as_posix()}. Install the managed startup stack first.")
    return root


def _restart_command(root: Path, switch: str) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / _RESTART_SCRIPT), switch]


def _redact(text: str) -> str:
    token = os.environ.get("AI_AGENT_TOKEN")
    return text.replace(token, "[redacted]") if token else text


def _import_failure(message: str, *, stderr: str | bytes | None, stdout: str | bytes | None) -> RuntimeReloadError:
    details = [message]
    for label, stream in (("stderr", stderr), ("stdout", stdout)):
        if isinstance(stream, bytes):  # TimeoutExpired can carry bytes even in text mode.
            stream = stream.decode(errors="replace")
        text = _redact(stream or "").strip()
        if len(text) > 1500:
            text = f"{text[:500]}\n[truncated]\n{text[-1000:]}"
        if text:
            details.append(f"{label}: {text}")
    return RuntimeReloadError("\n".join(details))


def _check_python_imports(
    root: Path, platform_name: str, run: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    venv_python = root / (".venv/Scripts/python.exe" if platform_name == "nt" else ".venv/bin/python")
    try:
        python_exe = str(venv_python) if venv_python.is_file() else sys.executable
        result = run(
            [python_exe, "-c", "import runtime.server, adapters.textual.app"],
            cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        raise _import_failure("Python import smoke check timed out after 15 seconds; reload aborted.",
                              stderr=error.stderr, stdout=error.stdout) from None
    except OSError as error:
        raise RuntimeReloadError(_redact(f"Cannot run the Python import smoke check: {error}")) from None
    if result.returncode:
        raise _import_failure(f"Python import smoke check failed (exit {result.returncode}); reload aborted.",
                              stderr=result.stderr, stdout=result.stdout)


def run_reload_check(
    runtime: object, *, root: Path | None = None, platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    smoke_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    root = check_reload_preflight(runtime, root=root, platform_name=platform_name)
    # Keep the PowerShell runner contract independent of the Python subprocess.
    _check_python_imports(root, platform_name or os.name, subprocess.run if smoke_runner is None else smoke_runner)
    run = subprocess.run if runner is None else runner
    try:
        result = run(
            _restart_command(root, "-CheckOnly"), cwd=root, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeReloadError("Runtime reload check timed out after 25 seconds. Check the local stack and retry.") from None
    except OSError as error:
        raise RuntimeReloadError(_redact(f"Cannot run the PowerShell reload check: {error}")) from None

    stdout = _redact(result.stdout).strip()
    if result.returncode:
        details = "\n".join(part for part in (stdout, _redact(result.stderr).strip()) if part)
        message = f"Runtime reload check failed (exit {result.returncode})."
        raise RuntimeReloadError(f"{message}\n{details}" if details else message)
    return stdout


def trigger_runtime_reload(
    runtime: object, *, root: Path | None = None, platform_name: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    spawner: Callable[..., object] | None = None,
    smoke_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    root = _project_path(root)
    summary = run_reload_check(runtime, root=root, platform_name=platform_name, runner=runner, smoke_runner=smoke_runner)
    logs = root / "logs"
    prefix = f"runtime-reload-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"
    out_path = logs / f"{prefix}.out.log"
    err_path = logs / f"{prefix}.err.log"
    spawn = subprocess.Popen if spawner is None else spawner
    try:
        logs.mkdir(exist_ok=True)
        with out_path.open("xb") as out_f, err_path.open("xb") as err_f:
            spawn(
                _restart_command(root, "-NonInteractive"), cwd=root, stdin=subprocess.DEVNULL,
                stdout=out_f, stderr=err_f, close_fds=True,
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
            )
    except OSError as error:
        raise RuntimeReloadError(_redact(f"Cannot launch the runtime reload or open its logs: {error}")) from None

    return _redact(
        f"Runtime reload launched. Preflight: {summary or 'passed'}\n"
        f"Logs: {out_path} and {err_path}\n"
        "Refresh your browser in a few seconds, once the backend and Textual Serve are back up."
    )
