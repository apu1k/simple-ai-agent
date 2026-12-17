"""Host-owned snapshots of a verified guest workspace at Gate C epoch boundaries."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

from night_shifts.backends.hyperv_socket import FramedSocketTransport, HyperVSocketError
from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_runner import (
    _EXPORT_BYTES,
    GateBRunError,
    _export_digest,
    _export_list,
    _safe_rel_path,
    _write_export_sources,
)

_KEEP_EPOCHS = 5
_MAX_INDEX_BYTES = 16 * 1024**2
_EPOCH_DIR = re.compile(r"epoch_([0-9]{4,12})")
_SOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
MIN_FREE_DISK_BYTES = 15 * 1024**3
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _guest_rpc(
    transport: FramedSocketTransport, op: str, deadline: float, **args: Any,
) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if op == "run_command":
        # Leave time for the daemon to kill the process group and drain its pipes.
        if remaining < 8.0:
            return {}
        args["timeout_seconds"] = min(600, int(remaining - 7.0))
        args["cwd"] = "."
    if remaining <= 0:
        return {}
    try:
        reply = transport.request_json({"op": op, "args": args}, timeout_seconds=remaining)
    except HyperVSocketError:
        # Never consume a late reply as the result of a later request.
        if isinstance(transport, FramedSocketTransport):
            transport.close()
        return {}
    except Exception:  # noqa: BLE001 - optional maintenance and observations
        return {}
    if isinstance(reply, dict) and reply.get("ok") is True and isinstance(reply.get("data"), dict):
        return reply["data"]
    return {}


def _command_ok(data: dict[str, Any]) -> bool:
    return type(data.get("exit_code")) is int and data["exit_code"] == 0 and not data.get("timed_out")


def create_guest_wip_snapshot(
    transport: FramedSocketTransport, writable_git_sources: list[str], *, epoch: int, timeout: float = 20.0,
) -> dict[str, str]:
    """Pin tracked/staged WIP without moving HEAD, editing files or resetting the index."""
    if type(epoch) is not int or epoch < 0:
        raise ValueError("epoch must be a nonnegative integer")
    ref = f"refs/ai-agent/wip/epoch-{epoch:03d}"
    deadline = time.monotonic() + timeout
    result = {}
    for source in dict.fromkeys(writable_git_sources):
        data = _guest_rpc(transport, "run_command", deadline, source=source, argv=[
            "git", "--no-optional-locks", "-c", "user.name=Sandbox checkpoint",
            "-c", "user.email=sandbox-checkpoint@localhost", "stash", "create",
        ])
        output = data.get("stdout")
        oid = output.strip() if isinstance(output, str) else ""
        if not _command_ok(data) or not re.fullmatch(r"[0-9a-fA-F]{40}", oid):
            continue
        data = _guest_rpc(transport, "run_command", deadline, source=source, argv=["git", "update-ref", ref, oid])
        if _command_ok(data):
            result[source] = ref
    return result


def run_guest_verify_command(
    transport: FramedSocketTransport, source: str, command: str, *, timeout: float = 120.0,
    max_output_chars: int = 4000,
) -> dict[str, Any]:
    """Run the approved command in Linux and capture a bounded combined output tail."""
    if type(max_output_chars) is not int or max_output_chars < 0:
        raise ValueError("max_output_chars must be a nonnegative integer")
    # The daemon itself keeps a prefix. Tail in the guest first, preserving
    # failures from either the declared command or the output collector.
    deadline = time.monotonic() + timeout
    data = _guest_rpc(transport, "run_command", deadline, source=source, argv=[
        "/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c",
        '/bin/bash --noprofile --norc -c "$1" 2>&1 | /usr/bin/tail -c "$2"',
        "sandbox-verify", command, str(min(max_output_chars * 4, 256 * 1024)),
    ])
    exit_code = data.get("exit_code")
    output = "\n".join(data[key] for key in ("stdout", "stderr") if isinstance(data.get(key), str) and data[key])
    timed_out = data.get("timed_out") is True or (not data and time.monotonic() >= deadline)
    if timed_out:
        output = (output + "\nVerification timed out.").lstrip("\n")
    elif not data:
        output = "Verification could not run (guest unavailable or insufficient time)."
    return {"command": command, "source": source, "ok": _command_ok(data), "timed_out": timed_out,
            "exit_code": exit_code if type(exit_code) is int else None,
            "output_tail": output[-max_output_chars:] if max_output_chars else ""}


# Linux's fd-based rmtree does not follow symlinks, including ones replaced
# concurrently. Skip mount trees (including bind mounts), other users' files,
# and any directory overlapping a source advertised by the guest.
_CLEAN_TEMP = """\
import itertools, os, re, shutil, stat, sys, time

root = '/tmp'
cutoff = time.time() - 1800
protected = {resolved for path in [os.getcwd(), '/workspace', '/work', *sys.argv[1:]]
             for resolved in (os.path.normpath(path), os.path.realpath(path))}
with open('/proc/self/mountinfo', encoding='utf-8', errors='surrogateescape') as stream:
    mounts = [re.sub(r'\\\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]) for line in stream]
fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
cleaned = 0
ok = True
try:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError('safe cleanup unavailable')
    with os.scandir(fd) as entries:
        for entry in itertools.islice(entries, 4096):
            if cleaned >= 32:
                break
            if not entry.name.startswith(('pytest-of-', 'tmp', 'pip-')):
                continue
            path = root + '/' + entry.name
            if any(p == path or p.startswith(path + '/') or path.startswith(p.rstrip('/') + '/') for p in protected):
                continue
            if any(p == path or p.startswith(path + '/') for p in mounts):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mtime >= cutoff:
                    continue
                shutil.rmtree(entry.name, dir_fd=fd)
                cleaned += 1
            except FileNotFoundError:
                continue
            except OSError:
                ok = False
finally:
    os.close(fd)
print(cleaned)
sys.exit(0 if ok else 1)
"""


def cleanup_guest_temp(transport: FramedSocketTransport, *, timeout: float = 30.0) -> dict[str, Any]:
    """Best-effort cleanup inside the VM using the existing writable-source RPC."""
    deadline = time.monotonic() + timeout
    workspace = _guest_rpc(transport, "hello", deadline).get("workspace")
    sources = workspace.get("sources") if isinstance(workspace, dict) else None
    if not isinstance(sources, list) or not all(isinstance(item, dict) for item in sources):
        return {"cleaned": 0, "ok": False}
    source = next((item.get("name") for item in sources if item.get("access") == "writable"), None)
    if not isinstance(source, str) or not _SOURCE_NAME.fullmatch(source):
        return {"cleaned": 0, "ok": False}
    paths = [path for item in sources for key in ("workspace_path", "backing_path", "input_path")
             if isinstance(path := item.get(key), str) and path.startswith("/") and "\0" not in path]
    data = _guest_rpc(transport, "run_command", deadline, source=source,
                      argv=["/usr/bin/python3", "-I", "-c", _CLEAN_TEMP, *paths])
    output = str(data.get("stdout", "")).strip()
    count = int(output) if re.fullmatch(r"[0-9]{1,2}", output) else -1
    return {"cleaned": count if 0 <= count <= 32 else 0, "ok": _command_ok(data) and 0 <= count <= 32}


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    raw = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(raw) > _MAX_INDEX_BYTES:
        raise GateBRunError("checkpoint index is too large")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".checkpoint-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()  # Windows does not allow replacing an open file.
            os.replace(temp, path)
        finally:
            stream.close()
            temp.unlink(missing_ok=True)


def _read(directory: Directory, parts: tuple[str, ...], limit: int) -> bytes:
    with contextlib.ExitStack() as stack:
        for part in parts[:-1]:
            directory = stack.enter_context(directory.child(part))
        stream = stack.enter_context(directory.file(parts[-1]))
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise GateBRunError("checkpoint payload exceeds its recorded size")
    return value


def _read_index(directory: Directory, name: str, limit: int) -> dict[str, Any]:
    value = json.loads(_read(directory, (name,), limit))
    if not isinstance(value, dict):
        raise GateBRunError("invalid checkpoint index")
    return value


def _epoch_number(epoch: object) -> int:
    if type(epoch) is not int or not 0 <= epoch < 10**12:
        raise GateBRunError("invalid checkpoint epoch")
    return epoch


def _source_records(exported: dict[str, Any]) -> list[dict[str, Any]]:
    items = _export_list(exported.get("sources"))
    names = set()
    if len(items) > 32:
        raise GateBRunError("too many checkpoint sources")
    for item in items:
        if (not isinstance(item, dict) or not isinstance(name := item.get("source"), str)
                or not _SOURCE_NAME.fullmatch(name) or name in names or item.get("kind") not in ("git", "folder")):
            raise GateBRunError("invalid checkpoint source")
        _safe_rel_path(name)
        names.add(name)
    return items


def verify_export_sources(exported: dict[str, Any], expected: dict[str, str]) -> None:
    if {item["source"]: item["kind"] for item in _source_records(exported)} != expected:
        raise GateBRunError("checkpoint does not match approved writable sources")


def _export_index(exported: dict[str, Any]) -> dict[str, Any]:
    """Strip inline payloads; the saved body and each payload are verified separately."""
    sources = []
    for item in _source_records(exported):
        source = {key: item[key] for key in ("source", "kind")}
        if source["kind"] == "git":
            source.update(patch_sha256=item["patch_sha256"], patch_bytes=len(item.get("patch", "").encode("utf-8")))
            key = "untracked_files"
        else:
            source["deleted_files"] = sorted(item.get("deleted_files", []))
            key = "changed_files"
        source[key] = sorted(
            ({field: entry[field] for field in ("path", "size", "sha256")} for entry in item.get(key, [])),
            key=lambda entry: entry["path"],
        )
        sources.append(source)
    return {"sources": sorted(sources, key=lambda item: item["source"]),
            "total_exported_bytes": exported["total_exported_bytes"]}


def guest_export_fingerprint(
    transport: FramedSocketTransport, expected: dict[str, str], *, timeout: float,
) -> dict[str, Any] | None:
    """Compare exported code, including untracked and non-Git sources, not status samples."""
    exported = _guest_rpc(transport, "export_results", time.monotonic() + timeout)
    try:
        verify_export_sources(exported, expected)
        return _export_index(exported)
    except (GateBRunError, KeyError, TypeError, AttributeError):
        return None


def save_epoch_checkpoint(
    review_dir: Path, *, epoch: int, metadata: dict[str, Any], exported: dict[str, Any] | None = None,
    before_publish: Callable[[], None] | None = None,
) -> Path:
    """Publish a complete epoch, then atomically advance the pointer (one runner per job)."""
    epoch = _epoch_number(epoch)
    if not isinstance(metadata, dict):
        raise GateBRunError("checkpoint metadata must be an object")
    root = review_dir.absolute() / "checkpoints"
    if root.resolve() != root:
        raise GateBRunError("checkpoint root must not traverse links")
    root.mkdir(parents=True, exist_ok=True)
    with open_directory(root) as directory:
        latest = (_epoch_number(_read_index(directory, "latest.json", 1024).get("epoch"))
                  if os.path.lexists(root / "latest.json") else -1)
    if epoch <= latest:
        raise GateBRunError("checkpoint epochs must increase")
    target = root / f"epoch_{epoch:04d}"
    # An interrupted publish may leave an epoch directory not referenced by latest.
    if target.exists():
        shutil.rmtree(target)
    with tempfile.TemporaryDirectory(prefix=".epoch-", dir=root) as temp:
        staged = Path(temp) / "bundle"
        staged.mkdir()
        index = None
        if exported is not None:
            _write_export_sources(staged, exported, sync_payloads=True)
            index = _export_index(exported)
        _atomic_json(staged / "checkpoint.json", {"epoch": epoch, "metadata": metadata, "exported": index})
        if before_publish is not None:
            before_publish()  # Raising here leaves the previous checkpoint intact.
        staged.rename(target)
        try:
            _atomic_json(root / "latest.json", {"epoch": epoch})
        except OSError:
            shutil.rmtree(target, ignore_errors=True)
            raise
    # Retention is housekeeping; a published checkpoint is already committed.
    with contextlib.suppress(OSError):
        epochs = []
        for path in root.iterdir():
            match = _EPOCH_DIR.fullmatch(path.name)
            if match and int(match[1]) <= epoch:
                epochs.append((int(match[1]), path))
            elif match or path.name.startswith(".epoch-"):
                shutil.rmtree(path, ignore_errors=True)  # Unpublished leftovers.
        for _, path in sorted(epochs, reverse=True)[_KEEP_EPOCHS:]:
            shutil.rmtree(path, ignore_errors=True)
    return target / "checkpoint.json"


def _load_export(directory: Directory, index: dict[str, Any]) -> dict[str, Any]:
    remaining = _EXPORT_BYTES

    def payload(source: Directory, parts: tuple[str, ...], size: object, sha: object) -> bytes:
        nonlocal remaining
        if type(size) is not int or not 0 <= size <= remaining:
            raise GateBRunError("invalid checkpoint payload size")
        raw = _read(source, parts, size)
        if len(raw) != size or not _export_digest(sha, raw):
            raise GateBRunError("checkpoint payload failed integrity verification")
        remaining -= size
        return raw

    sources = []
    for item in _source_records(index):
        name, kind = item["source"], item["kind"]
        source: dict[str, Any] = {"source": name, "kind": kind}
        with directory.child("sources") as files, files.child(name) as src:
            if kind == "git":
                sha = item["patch_sha256"]
                raw = payload(src, ("changes.patch",), item["patch_bytes"], sha)
                source.update(patch=raw.decode("utf-8"), patch_sha256=sha)
                key, subdir = "untracked_files", "untracked"
            else:
                source["deleted_files"] = ["/".join(_safe_rel_path(p)) for p in _export_list(item["deleted_files"])]
                key, subdir = "changed_files", "changed"
            source[key] = [
                dict(entry, content_b64=base64.b64encode(payload(
                    src, (subdir, *_safe_rel_path(entry["path"])), entry["size"], entry["sha256"],
                )).decode("ascii")) for entry in _export_list(item[key])
            ]
        sources.append(source)
    total = _EXPORT_BYTES - remaining
    if type(index.get("total_exported_bytes")) is not int or index["total_exported_bytes"] != total:
        raise GateBRunError("invalid checkpoint export total")
    return {"sources": sources, "total_exported_bytes": total}


def load_latest_checkpoint(review_dir: Path) -> dict[str, Any] | None:
    """Load a published checkpoint. Corrupt checkpoints fail closed, not as a fresh start."""
    root = review_dir.absolute() / "checkpoints"
    if not os.path.lexists(root):
        return None
    with open_directory(root) as directory:
        if not os.path.lexists(root / "latest.json"):
            return None  # The first publication may not have reached its atomic commit point.
        epoch = _epoch_number(_read_index(directory, "latest.json", 1024).get("epoch"))
        with directory.child(f"epoch_{epoch:04d}") as saved:
            checkpoint = _read_index(saved, "checkpoint.json", _MAX_INDEX_BYTES)
            if _epoch_number(checkpoint.get("epoch")) != epoch or not isinstance(checkpoint.get("metadata"), dict):
                raise GateBRunError("checkpoint does not match its latest pointer")
            index = checkpoint["exported"]
            if index is not None:
                checkpoint["exported"] = _load_export(saved, index)
    return checkpoint


# The current guest write_file RPC is UTF-8 only. Stage binary data as base64
# and decode inside the disposable guest (fixed script, no shell interpolation).
_DECODE_FILE = """\
import base64, pathlib, sys
encoded, path = map(pathlib.Path, sys.argv[1:])
if path.resolve() != pathlib.Path.cwd().resolve() / path:
    raise ValueError('unexpected link on checkpoint path')
path.parent.mkdir(parents=True, exist_ok=True)
path.write_bytes(base64.b64decode(encoded.read_bytes(), validate=True))
encoded.unlink()
"""
_DELETE_FILE = """\
import pathlib, sys
path = pathlib.Path(sys.argv[1])
if path.resolve() != pathlib.Path.cwd().resolve() / path:
    raise ValueError('unexpected link on checkpoint path')
path.unlink()
for parent in path.parents:
    if parent == pathlib.Path('.') or any(parent.iterdir()):
        break
    parent.rmdir()
"""


def replay_checkpoint_into_guest(
    transport: FramedSocketTransport, checkpoint: dict[str, Any], *, timeout: float = 60.0,
) -> None:
    """Replay only into a fresh, verified guest. Refuse to run a session after a partial replay."""
    exported = checkpoint.get("exported")
    if exported is None:
        return
    if not 0 < timeout <= 600:
        raise ValueError("checkpoint replay timeout must be positive and at most 600 seconds")
    deadline = time.monotonic() + timeout

    def rpc(op: str, **args: Any) -> dict[str, Any]:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise GateBRunError("checkpoint replay timed out")
        if op == "run_command":
            args["timeout_seconds"] = seconds
        response = transport.request_json({"op": op, "args": args}, timeout_seconds=seconds)
        data = response.get("data")
        if response.get("ok") is not True or not isinstance(data, dict):
            raise GateBRunError(f"checkpoint replay {op} failed")
        if op == "run_command" and (data.get("timed_out") or data.get("exit_code") != 0):
            raise GateBRunError("checkpoint replay command failed")
        return data

    python_bin: str | None = None

    def run_python(source: str, script: str, *script_args: str) -> None:
        nonlocal python_bin
        candidates = (python_bin,) if python_bin else ("python3", "python")
        last_error: GateBRunError | None = None
        for exe in candidates:
            try:
                rpc("run_command", source=source, argv=[exe, "-I", "-c", script, *script_args])
                python_bin = exe
                return
            except GateBRunError as exc:
                last_error = exc
        raise last_error or GateBRunError("checkpoint replay command failed")

    def write(name: str, path: str, content: str) -> None:
        data = rpc("write_file", source=name, path=path, content=content)
        if data.get("path") != path or not _export_digest(data.get("sha256"), content.encode("utf-8")):
            raise GateBRunError("checkpoint write receipt mismatch")

    for item in _source_records(exported):
        name = item["source"]
        if item["kind"] == "git":
            patch = item.get("patch", "")
            if patch:
                if not _export_digest(item["patch_sha256"], patch.encode("utf-8")):
                    raise GateBRunError("invalid checkpoint patch digest")
                temp = f".sandbox-replay-{uuid.uuid4().hex}.patch"
                write(name, temp, patch)
                # --index also preserves whether a newly added file belongs in
                # the patch or the untracked file list in the next export.
                rpc("run_command", source=name, argv=[
                    "git", "-c", "core.autocrlf=false", "apply", "--index", "--whitespace=nowarn", "--", temp,
                ])
                run_python(name, _DELETE_FILE, temp)
            entries = item.get("untracked_files", [])
        else:
            for path in _export_list(item.get("deleted_files", [])):
                rel = "/".join(_safe_rel_path(path))
                run_python(name, _DELETE_FILE, rel)
            entries = item.get("changed_files", [])
        for entry in _export_list(entries):
            path = "/".join(_safe_rel_path(entry["path"]))
            raw = base64.b64decode(entry["content_b64"], validate=True)
            if len(raw) != entry["size"] or not _export_digest(entry["sha256"], raw):
                raise GateBRunError("invalid checkpoint file payload")
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                content = None
            # Also use the binary path when request-side JSON escaping would
            # blow up a valid base64 export (e.g. a file full of NUL bytes).
            if (content is not None and path == path.strip()
                    and len(json.dumps(content, ensure_ascii=False).encode("utf-8")) < _EXPORT_BYTES):
                write(name, path, content)
            else:
                temp = f".sandbox-replay-{uuid.uuid4().hex}.b64"
                write(name, temp, entry["content_b64"])
                run_python(name, _DECODE_FILE, temp, path)
    if _export_index(rpc("export_results")) != _export_index(exported):
        raise GateBRunError("guest export did not match the replayed checkpoint")


class WindowsSleepInhibitor:
    """Hold a Windows system-awake request for the current job thread."""

    def __enter__(self) -> Self:
        self._previous = 0
        if sys.platform == "win32":
            with contextlib.suppress(AttributeError, OSError):
                self._previous = ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._previous:
            with contextlib.suppress(AttributeError, OSError):
                ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | (self._previous & 0xFFFFFFFF))


def check_free_disk_bytes(path: Path, *, min_free_bytes: int = MIN_FREE_DISK_BYTES) -> tuple[bool, int]:
    """Check the drive of the nearest existing ancestor of a planned output path."""
    path = path.absolute()
    while True:
        try:
            free = shutil.disk_usage(path).free
            return free >= min_free_bytes, free
        except FileNotFoundError:
            if path == path.parent:
                return False, 0
            path = path.parent
        except OSError:
            return False, 0
