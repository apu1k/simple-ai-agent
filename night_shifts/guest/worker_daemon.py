#!/usr/bin/env python3
"""Guest Night Shift worker daemon serving framed JSON RPC over Linux AF_VSOCK.

Standard-library-only so it runs directly on Ubuntu with ``/usr/bin/python3``.
Expects ``prepare_workspace.py`` to have already verified the input DVD and
written ``workspace_ready.json``.

Supported RPC operations:
- ``hello``: returns verified workspace metadata and runtime environment info.
- ``list_files``: lists files/dirs under a named workspace source.
- ``read_file``: reads a UTF-8 file (optional line range) from a workspace source.
- ``search_text``: searches exact text within a workspace source.
- ``apply_patch``: exact-match find/replace in a **writable** source.
- ``write_file``: writes/creates a file in a **writable** source.
- ``run_command``: executes a general build/test command inside a **writable**
  source with timeout and bounded output (with the pre-baked venv on PATH).
- ``export_results``: returns unified ``git diff`` + untracked files for every
  writable ``git`` source and modified/added/deleted files for every writable
  ``folder`` source, without mounting any output disk on Windows.
- ``shutdown``: acknowledges and exits cleanly so systemd powers off the VM.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import platform
import signal
import socket
import struct
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

VSOCK_PORT = 0x4E53
_HEADER = struct.Struct(">I")
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_READ_BYTES = 256 * 1024
MAX_COMMAND_OUTPUT_BYTES = 256 * 1024
MAX_EXPORT_BYTES = 12 * 1024 * 1024


class WorkerRpcError(RuntimeError):
    """Structured error returned to the host controller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _send_json(sock: socket.socket, obj: dict[str, Any]) -> None:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise WorkerRpcError("response_too_large", f"response exceeds {MAX_FRAME_BYTES} bytes")
    sock.sendall(_HEADER.pack(len(raw)) + raw)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("peer closed connection")
        buf.extend(chunk)
    return bytes(buf)


def _recv_json(sock: socket.socket) -> dict[str, Any]:
    (length,) = _HEADER.unpack(_recv_exact(sock, _HEADER.size))
    if length == 0 or length > MAX_FRAME_BYTES:
        raise WorkerRpcError("invalid_frame", f"frame length {length} outside bounds")
    raw = _recv_exact(sock, length)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise WorkerRpcError("invalid_request", "request must be a JSON object")
    return parsed


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class GuestWorkerHandler:
    """Stateless-per-request dispatcher backed by a verified workspace receipt."""

    def __init__(
        self,
        ready_info: dict[str, Any],
        *,
        venv_bin: Path | None = None,
    ) -> None:
        self.ready_info = ready_info
        self.venv_bin = venv_bin
        self.sources: dict[str, dict[str, Any]] = {
            src["name"]: src for src in ready_info.get("sources", [])
        }
        self.should_shutdown = False

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        args = request.get("args", {})
        if not isinstance(op, str) or not isinstance(args, dict):
            return {"ok": False, "error": {"code": "invalid_request", "message": "expected op and args"}}
        try:
            if op == "hello":
                data = self._op_hello()
            elif op == "list_files":
                data = self._op_list_files(args)
            elif op == "read_file":
                data = self._op_read_file(args)
            elif op == "search_text":
                data = self._op_search_text(args)
            elif op == "apply_patch":
                data = self._op_apply_patch(args)
            elif op == "write_file":
                data = self._op_write_file(args)
            elif op == "run_command":
                data = self._op_run_command(args)
            elif op == "export_results":
                data = self._op_export_results(args)
            elif op == "shutdown":
                self.should_shutdown = True
                data = {"status": "shutting_down"}
            else:
                raise WorkerRpcError("unknown_op", f"unsupported operation: {op!r}")
            return {"ok": True, "data": data}
        except WorkerRpcError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:
            return {"ok": False, "error": {"code": "internal_error", "message": str(exc)}}

    def _get_source(self, name: Any, *, writable: bool = False) -> tuple[dict[str, Any], Path]:
        if not isinstance(name, str) or name not in self.sources:
            raise WorkerRpcError("unknown_source", f"unknown workspace source: {name!r}")
        src = self.sources[name]
        if writable and src.get("access") != "writable":
            raise WorkerRpcError("read_only_source", f"source {name!r} is read-only")
        return src, Path(src["backing_path"]).resolve()

    def _resolve_in_source(self, root: Path, rel_path: Any, *, allow_root: bool = False) -> Path:
        if not isinstance(rel_path, str):
            raise WorkerRpcError("invalid_path", "path must be a string")
        cleaned = rel_path.strip()
        if cleaned in ("", "."):
            if allow_root:
                return root
            raise WorkerRpcError("invalid_path", "file path must not be empty")
        if cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
            raise WorkerRpcError("invalid_path", f"invalid relative path: {rel_path!r}")
        parts = cleaned.split("/")
        if any(p in ("", ".", "..") or p == ".git" for p in parts):
            raise WorkerRpcError("invalid_path", f"disallowed path component in {rel_path!r}")
        candidate = (root / cleaned).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise WorkerRpcError("path_escape", f"path escapes source root: {rel_path!r}") from exc
        return candidate

    def _op_hello(self) -> dict[str, Any]:
        return {
            "workspace": self.ready_info,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "kernel": platform.release(),
            "venv_present": bool(self.venv_bin and self.venv_bin.is_dir()),
            "capabilities": ["apply_patch_edits", "search_text_scope"],
        }

    def _op_list_files(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"))
        target = self._resolve_in_source(root, args.get("path", "."), allow_root=True)
        max_entries = int(args.get("max_entries", 500))
        if not target.is_dir():
            raise WorkerRpcError("not_a_directory", "requested path is not a directory")
        entries: list[str] = []
        truncated = False
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                entries.append(rel)
                if len(entries) >= max_entries:
                    truncated = True
                    break
            if truncated:
                break
        return {"files": entries, "truncated": truncated}

    def _op_read_file(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"))
        target = self._resolve_in_source(root, args.get("path"))
        if not target.is_file():
            raise WorkerRpcError("not_found", f"file not found: {args.get('path')!r}")
        raw = target.read_bytes()
        if len(raw) > MAX_READ_BYTES and args.get("start_line") is None:
            raise WorkerRpcError("file_too_large", "file exceeds read limit; pass start_line/end_line")
        text = raw.decode("utf-8", errors="replace")
        start_line = args.get("start_line")
        end_line = args.get("end_line")
        lines = text.splitlines(keepends=True)
        total_lines = len(lines)
        if start_line is not None or end_line is not None:
            s = max(1, int(start_line or 1))
            e = min(total_lines, int(end_line or total_lines))
            content = "".join(lines[s - 1 : e])
            if len(content.encode("utf-8")) > MAX_READ_BYTES:
                raise WorkerRpcError("range_too_large", "requested line range exceeds read limit")
        else:
            content = text
        return {
            "path": target.relative_to(root).as_posix(),
            "sha256": _sha256_bytes(raw),
            "size": len(raw),
            "total_lines": total_lines,
            "content": content,
        }

    def _op_search_text(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"))
        query = args.get("query")
        if not isinstance(query, str) or not query:
            raise WorkerRpcError("invalid_query", "query must be a non-empty string")
        path = args.get("path", ".")
        if not isinstance(path, str) or not path.strip() or ".git" in path.strip().casefold().split("/"):
            raise WorkerRpcError("invalid_path", "expected a relative search path outside .git")
        target = self._resolve_in_source(root, path, allow_root=True)
        if any(part.casefold() == ".git" for part in target.relative_to(root).parts):
            raise WorkerRpcError("invalid_path", "cannot search .git")
        pattern = args.get("file_pattern", "*")
        if (not isinstance(pattern, str) or not pattern.strip() or pattern.casefold() in (".", "..", ".git")
                or any(char in pattern for char in ("/", "\\", "\x00"))):
            raise WorkerRpcError("invalid_pattern", "file_pattern must be a filename glob without path components")
        walk: Iterable[tuple[str, list[str], list[str]]]
        if target.is_file():
            walk = [(str(target.parent), [], [target.name])]
        elif target.is_dir():
            walk = os.walk(target)
        else:
            raise WorkerRpcError("not_found", "search path is not a file or directory")
        max_matches = min(int(args.get("max_matches", 100)), 500)
        matches: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in walk:
            dirnames[:] = sorted(d for d in dirnames if d.casefold() not in (".git", "__pycache__", ".venv"))
            for fname in sorted(filenames):
                if fname.casefold() == ".git" or not fnmatch.fnmatchcase(fname, pattern):
                    continue
                full = Path(dirpath) / fname
                try:
                    if full.is_symlink() or not full.is_file() or full.stat().st_size > 2 * 1024 * 1024:
                        continue
                    data = full.read_bytes()
                except OSError:
                    continue
                if b"\x00" in data:
                    continue
                text = data.decode("utf-8", errors="replace")
                if query not in text:
                    continue
                rel = full.relative_to(root).as_posix()
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        matches.append({"path": rel, "line": lineno, "text": line[:300]})
                        if len(matches) >= max_matches:
                            return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}

    def _op_apply_patch(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"), writable=True)
        target = self._resolve_in_source(root, args.get("path"))
        multi_edit = "edits" in args
        if multi_edit:
            if "find" in args or "replace" in args:
                raise WorkerRpcError("invalid_patch", "supply either edits or find/replace, not both")
            edits = args["edits"]
            if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
                raise WorkerRpcError("invalid_patch", "edits must be a list of 1 to 32 replacements")
        else:
            edits = [{"find": args.get("find"), "replace": args.get("replace")}]
        for edit in edits:
            if (not isinstance(edit, dict) or edit.keys() != {"find", "replace"}
                    or not isinstance(edit["find"], str) or not edit["find"]
                    or not isinstance(edit["replace"], str)):
                raise WorkerRpcError("invalid_patch", "find (non-empty) and replace strings required")
        if not target.is_file():
            raise WorkerRpcError("not_found", f"file not found: {args.get('path')!r}")
        raw = target.read_bytes()
        expected_sha = args.get("expected_sha256")
        if expected_sha is not None and _sha256_bytes(raw) != expected_sha:
            raise WorkerRpcError("sha_mismatch", "file content changed before patch")
        text = raw.decode("utf-8")
        for index, edit in enumerate(edits, start=1):
            find = edit["find"]
            if multi_edit:
                start = text.find(find)
                if start < 0 or text.find(find, start + 1) >= 0:
                    raise WorkerRpcError("patch_not_unique", f"edit {index}: find must match exactly once")
            else:
                count = text.count(find)
                if count != 1:
                    raise WorkerRpcError("patch_not_unique", f"expected exactly 1 match for find block, found {count}")
            text = text.replace(find, edit["replace"], 1)
        updated = text.encode("utf-8")
        target.write_bytes(updated)
        receipt = {
            "path": target.relative_to(root).as_posix(),
            "sha256": _sha256_bytes(updated),
            "size": len(updated),
        }
        if multi_edit:
            receipt["edits_applied"] = len(edits)
        return receipt

    def _op_write_file(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"), writable=True)
        target = self._resolve_in_source(root, args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            raise WorkerRpcError("invalid_content", "content must be a UTF-8 string")
        data = content.encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {
            "path": target.relative_to(root).as_posix(),
            "sha256": _sha256_bytes(data),
            "size": len(data),
        }

    def _op_run_command(self, args: dict[str, Any]) -> dict[str, Any]:
        _, root = self._get_source(args.get("source"), writable=True)
        argv = args.get("argv")
        shell_cmd = args.get("command")
        if argv is not None:
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
                raise WorkerRpcError("invalid_command", "argv must be a non-empty list of strings")
            cmd: list[str] = argv
        elif isinstance(shell_cmd, str) and shell_cmd.strip():
            # A login shell can reset PATH and silently bypass the worker venv.
            cmd = ["/bin/bash", "--noprofile", "--norc", "-c", shell_cmd] if os.name == "posix" else ["cmd", "/c", shell_cmd]
        else:
            raise WorkerRpcError("invalid_command", "provide either argv or command")

        subdir = args.get("cwd", ".")
        cwd = self._resolve_in_source(root, subdir, allow_root=True)
        if not cwd.is_dir():
            raise WorkerRpcError("invalid_cwd", "cwd is not a directory")

        timeout = min(max(float(args.get("timeout_seconds", 120.0)), 1.0), 600.0)
        env = dict(os.environ)
        env.pop("BASH_ENV", None)
        if self.venv_bin and self.venv_bin.is_dir():
            env["VIRTUAL_ENV"] = str(self.venv_bin.parent)
            env["PATH"] = f"{self.venv_bin}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        timed_out = False
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if os.name == "posix" and killpg is not None and sigkill is not None:
                try:
                    killpg(proc.pid, sigkill)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            stdout_b, stderr_b = proc.communicate(timeout=5.0)

        truncated = len(stdout_b) > MAX_COMMAND_OUTPUT_BYTES or len(stderr_b) > MAX_COMMAND_OUTPUT_BYTES
        return {
            "exit_code": proc.returncode,
            "timed_out": timed_out,
            "truncated": truncated,
            "stdout": stdout_b[:MAX_COMMAND_OUTPUT_BYTES].decode("utf-8", errors="replace"),
            "stderr": stderr_b[:MAX_COMMAND_OUTPUT_BYTES].decode("utf-8", errors="replace"),
        }

    def _op_export_results(self, _args: dict[str, Any]) -> dict[str, Any]:
        exported: list[dict[str, Any]] = []
        budget_used = 0

        for name, src in self.sources.items():
            if src.get("access") != "writable":
                continue
            root = Path(src["backing_path"]).resolve()
            kind = src["kind"]

            if kind == "git":
                diff_res = subprocess.run(
                    ["git", "diff", "--binary", "HEAD"],
                    cwd=str(root),
                    capture_output=True,
                    check=False,
                )
                if diff_res.returncode != 0:
                    raise WorkerRpcError("git_diff_failed", diff_res.stderr.decode("utf-8", errors="replace"))
                patch_bytes = diff_res.stdout
                budget_used += len(patch_bytes)
                if budget_used > MAX_EXPORT_BYTES:
                    raise WorkerRpcError("export_too_large", "exported patch exceeds size budget")

                untracked_res = subprocess.run(
                    ["git", "ls-files", "--others", "--exclude-standard", "-z"],
                    cwd=str(root),
                    capture_output=True,
                    check=False,
                )
                untracked_files: list[dict[str, Any]] = []
                for raw_name in untracked_res.stdout.split(b"\x00"):
                    if not raw_name:
                        continue
                    rel = raw_name.decode("utf-8")
                    fpath = root.joinpath(*rel.split("/"))
                    if not fpath.is_file() or fpath.is_symlink():
                        continue
                    content = fpath.read_bytes()
                    budget_used += len(content)
                    if budget_used > MAX_EXPORT_BYTES:
                        raise WorkerRpcError("export_too_large", "exported files exceed size budget")
                    untracked_files.append(
                        {
                            "path": rel,
                            "size": len(content),
                            "sha256": _sha256_bytes(content),
                            "content_b64": base64.b64encode(content).decode("ascii"),
                        }
                    )
                exported.append(
                    {
                        "source": name,
                        "kind": "git",
                        "patch": patch_bytes.decode("utf-8", errors="replace"),
                        "patch_sha256": _sha256_bytes(patch_bytes),
                        "untracked_files": untracked_files,
                    }
                )
            else:
                input_root = Path(src["input_path"]).resolve()
                added_or_modified: list[dict[str, Any]] = []
                deleted: list[str] = []

                base_files = _snapshot_files(input_root)
                curr_files = _snapshot_files(root)
                for rel in sorted(set(base_files) - set(curr_files)):
                    deleted.append(rel)
                for rel in sorted(curr_files):
                    curr_path = root.joinpath(*rel.split("/"))
                    data = curr_path.read_bytes()
                    digest = _sha256_bytes(data)
                    if base_files.get(rel) != digest:
                        budget_used += len(data)
                        if budget_used > MAX_EXPORT_BYTES:
                            raise WorkerRpcError("export_too_large", "exported folder diff exceeds size budget")
                        added_or_modified.append(
                            {
                                "path": rel,
                                "size": len(data),
                                "sha256": digest,
                                "content_b64": base64.b64encode(data).decode("ascii"),
                            }
                        )
                exported.append(
                    {
                        "source": name,
                        "kind": "folder",
                        "changed_files": added_or_modified,
                        "deleted_files": deleted,
                    }
                )

        return {"sources": exported, "total_exported_bytes": budget_used}


def _snapshot_files(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.is_dir():
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            result[rel] = _sha256_bytes(full.read_bytes())
    return result


def serve_connection(conn: socket.socket, handler: GuestWorkerHandler) -> None:
    """Serve sequential RPC frames on a single connected socket until EOF or shutdown."""
    while not handler.should_shutdown:
        try:
            req = _recv_json(conn)
        except EOFError:
            return
        resp = handler.handle(req)
        _send_json(conn, resp)


def serve_vsock(handler: GuestWorkerHandler, *, port: int = VSOCK_PORT) -> None:
    """Listen on Linux AF_VSOCK and handle host connections until shutdown."""
    af_vsock = getattr(socket, "AF_VSOCK", None)
    cid_any = getattr(socket, "VMADDR_CID_ANY", 0xFFFFFFFF)
    if af_vsock is None:
        raise RuntimeError("AF_VSOCK is not available on this platform")
    server = socket.socket(af_vsock, socket.SOCK_STREAM)
    try:
        server.bind((cid_any, port))
        server.listen(1)
        while not handler.should_shutdown:
            conn, _addr = server.accept()
            with conn:
                serve_connection(conn, handler)
    finally:
        server.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ready-file",
        type=Path,
        default=Path("/run/night-shift/workspace_ready.json"),
    )
    parser.add_argument("--venv-bin", type=Path, default=Path("/opt/night-shift/venv/bin"))
    parser.add_argument("--port", type=int, default=VSOCK_PORT)
    args = parser.parse_args(argv)

    ready_info = json.loads(args.ready_file.read_text(encoding="utf-8"))
    handler = GuestWorkerHandler(ready_info, venv_bin=args.venv_bin)
    serve_vsock(handler, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
