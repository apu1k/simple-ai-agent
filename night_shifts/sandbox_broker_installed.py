"""Fixed SYSTEM task for Gate D1. Never imports an SDK or the model runner."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, Protocol

from night_shifts.backends.hyperv import HyperVConfig, HyperVError, HyperVSandboxController, SubprocessPowerShellRunner
from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_profile import PreviewError
from night_shifts.models import SandboxRecord, SandboxSpec, SandboxStatus
from night_shifts.sandbox_broker_protocol import (
    INSTALL_NAME,
    MAX_REQUEST_BYTES,
    WORKER_IMAGE_FILENAME,
    WORKER_IMAGE_SHA256,
    SandboxBrokerError,
    decode_request,
    validate_iso_header,
    validate_receipt,
)
from night_shifts.storage import SandboxStore

_ROOT = Path(__file__).absolute().parents[2]
_REQUEST = re.compile(r"([0-9a-f]{32})\.json")
_MAX_PER_RUN = 16
_MAX_SCAN = 4096
_DISK_RESERVE = 2 * 1024**3
_CHUNK = 1024 * 1024


class Lifecycle(Protocol):
    def create(self, *, job_id: str, spec: SandboxSpec, input_iso: Path | None = None) -> SandboxRecord: ...
    def start(self, sandbox: SandboxRecord) -> None: ...
    def vm_id(self, sandbox: SandboxRecord) -> str: ...
    def destroy(self, sandbox: SandboxRecord) -> None: ...


class ProtectedRunner(SubprocessPowerShellRunner):
    def run(self, script: Path, arguments: Sequence[str]) -> str:
        try:
            return super().run(script, arguments)
        except HyperVError:
            raise HyperVError("protected Hyper-V operation did not complete successfully") from None


def _windows_directory() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    count = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
    if not 0 < count < len(buf):
        raise SandboxBrokerError("Windows directory unavailable")
    return Path(buf.value)


def _installed_root() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, buf) != 0:
        raise SandboxBrokerError("Program Files unavailable")
    return Path(buf.value) / INSTALL_NAME


def _is_system() -> bool:
    api = ctypes.windll.advapi32
    open_token = api.OpenProcessToken
    open_token.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    open_token.restype = wintypes.BOOL
    get_info = api.GetTokenInformation
    get_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD))
    get_info.restype = wintypes.BOOL
    known_sid = api.IsWellKnownSid
    known_sid.argtypes = (ctypes.c_void_p, ctypes.c_int)
    known_sid.restype = wintypes.BOOL
    close = ctypes.windll.kernel32.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not open_token(wintypes.HANDLE(-1), 0x0008, ctypes.byref(token)):
        return False
    try:
        size = wintypes.DWORD()
        get_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not ctypes.sizeof(ctypes.c_void_p) <= size.value <= 64 * 1024:
            return False
        buf = ctypes.create_string_buffer(size.value)
        if not get_info(token, 1, buf, size.value, ctypes.byref(size)):
            return False
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        return bool(sid and known_sid(sid, 22))  # WinLocalSystemSid
    finally:
        close(token)


def _environment(root: Path) -> Path:
    windows = _windows_directory()
    system = windows / "System32"
    ps = system / "WindowsPowerShell/v1.0"
    computer = ctypes.create_unicode_buffer(256)
    length = wintypes.DWORD(len(computer))
    if not ctypes.windll.kernel32.GetComputerNameW(computer, ctypes.byref(length)):
        raise SandboxBrokerError("local computer name unavailable")
    os.environ.clear()
    os.environ.update(
        SystemRoot=str(windows), WINDIR=str(windows), ComSpec=str(system / "cmd.exe"),
        COMPUTERNAME=computer.value, PATHEXT=".COM;.EXE;.BAT;.CMD", PATH=f"{system};{ps}",
        PSModulePath=str(ps / "Modules"), TEMP=str(root / "scratch"), TMP=str(root / "scratch"),
    )
    return ps / "powershell.exe"


@contextmanager
def _broker_lock(path: Path) -> Iterator[None]:
    import msvcrt

    with path.open("a+b") as stream:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _publish(root: Path, request: dict[str, Any], *, ok: bool, **result: Any) -> None:
    receipt = validate_receipt(
        {"request_id": request["request_id"], "action": request["action"], "ok": ok, **result},
        expected_request_id=request["request_id"], expected_action=request["action"],
    )
    directory = root / "receipts"
    path = directory / f"{receipt['request_id']}.json"
    pending = directory / f".{uuid.uuid4().hex}.tmp"
    try:
        with pending.open("xb") as out:
            out.write(json.dumps(receipt, sort_keys=True).encode("ascii"))
            out.flush()
            os.fsync(out.fileno())
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _copy_input(inbox: Directory, request: dict[str, Any], target: Path) -> None:
    # Open no-follow with deny-write/delete sharing; pin every ancestor. Never
    # attach a file under the operator-writable inbox, or unlink from it as SYSTEM.
    import shutil

    with inbox.file(f"{request['request_id']}.iso") as source:
        size = os.fstat(source.fileno()).st_size
        validate_iso_header(source, size)
        if shutil.disk_usage(target.parent).free < size + _DISK_RESERVE:
            raise SandboxBrokerError("not enough free protected staging space")
        digest = hashlib.sha256()
        remaining = size
        with target.open("xb") as out:
            while remaining:
                data = source.read(min(_CHUNK, remaining))
                if not data:
                    raise SandboxBrokerError("truncated input ISO")
                out.write(data)
                digest.update(data)
                remaining -= len(data)
            if source.read(1) or not hmac.compare_digest(digest.hexdigest(), request["iso_sha256"]):
                raise SandboxBrokerError("input ISO failed digest verification")
            out.flush()
            os.fsync(out.fileno())


class _Broker:
    def __init__(self, root: Path, controller: Lifecycle, store: SandboxStore, db: sqlite3.Connection):
        self.root = root
        self.controller = controller
        self.store = store
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, action TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs (job_id TEXT PRIMARY KEY, start_id TEXT UNIQUE,
                open INTEGER NOT NULL CHECK(open IN (0,1)), sandbox_id TEXT UNIQUE);
        """)

    def _media(self, request_id: str) -> Path:
        # request_id is either protocol-validated or read from the protected DB.
        return self.root / "media" / f"{request_id}.iso"

    def _active(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM jobs WHERE open=1").fetchone()[0])

    def _close(self, job_id: str, start_id: str) -> None:
        self._media(start_id).unlink(missing_ok=True)
        self.db.execute("UPDATE jobs SET open=0 WHERE job_id=?", (job_id,))

    def _start(self, request: dict[str, Any], inbox: Directory) -> tuple[bool, dict[str, Any]]:
        job_id, request_id = request["job_id"], request["request_id"]
        if self.db.execute("SELECT 1 FROM jobs WHERE job_id=?", (job_id,)).fetchone():
            return False, {"error_code": "job_already_registered"}
        if self._active():
            return False, {"error_code": "broker_busy"}
        # Autocommit before staging or invoking Hyper-V. A crash here consumes
        # the slot until explicit job-scoped recovery, never a second start.
        self.db.execute("INSERT INTO jobs (job_id, start_id, open) VALUES (?, ?, 1)", (job_id, request_id))
        media = self._media(request_id)
        try:
            _copy_input(inbox, request, media)
        except (PreviewError, OSError, SandboxBrokerError):
            self._close(job_id, request_id)  # No VM call has occurred.
            return False, {"error_code": "invalid_media"}
        record = self.controller.create(
            job_id=job_id, input_iso=media,
            spec=SandboxSpec(cpu_count=request["cpus"], memory_mb=request["memory_mb"], network_enabled=False),
        )
        self.db.execute("UPDATE jobs SET sandbox_id=? WHERE job_id=?", (record.sandbox_id, job_id))
        self.controller.start(record)
        return True, {"sandbox_id": record.sandbox_id, "vm_id": self.controller.vm_id(record)}

    def _remove(self, request: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        if request["action"] == "destroy_vm":
            row = self.db.execute("SELECT * FROM jobs WHERE sandbox_id=?", (request["sandbox_id"],)).fetchone()
            if row is None:
                return False, {"error_code": "sandbox_not_owned"}
        else:
            row = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (request["job_id"],)).fetchone()
            if row is None:
                # Fence an unwitnessed start of this exact job: if it was still
                # in the inbox, it can no longer start after this confirmation.
                self.db.execute("INSERT INTO jobs (job_id, open) VALUES (?, 0)", (request["job_id"],))
                return True, {"already_absent": True}
        if not row["open"]:
            return True, {"already_absent": True}
        job_id = row["job_id"]
        record_id = row["sandbox_id"]
        if record_id is not None:
            record = self.store.get(record_id)
            if record is None or record.job_id != job_id:
                return False, {"error_code": "cleanup_unconfirmed"}
        else:
            # HyperVSandboxController writes its protected record before VM or
            # disk creation. This handles a crash before the broker bound the ID.
            records = self.store.list(job_id=job_id)
            if len(records) > 1:
                return False, {"error_code": "cleanup_unconfirmed"}
            record = records[0] if records else None
        if record is not None and record.status is not SandboxStatus.DESTROYED:
            self.controller.destroy(record)
        self._close(job_id, row["start_id"])
        return True, {"already_absent": record is None}

    def process(self, inbox: Directory, filename: str, request_id: str) -> bool:
        if (self.root / "receipts" / filename).is_file():
            return False
        prior = self.db.execute("SELECT action FROM requests WHERE request_id=?", (request_id,)).fetchone()
        if prior is not None:
            _publish(self.root, {"request_id": request_id, "action": prior["action"]}, ok=False,
                     error_code="lifecycle_unknown")
            return True
        try:
            with inbox.file(filename) as stream:
                request = decode_request(stream.read(MAX_REQUEST_BYTES + 1))
            if request["request_id"] != request_id:
                return False
        except (OSError, PreviewError, SandboxBrokerError):
            # There is no trusted action to bind a receipt to. Never rename or
            # delete an operator-owned file as SYSTEM. The client owns retirement.
            return False
        action = request["action"]
        self.db.execute("INSERT INTO requests VALUES (?, ?)", (request_id, action))
        try:
            if action == "start_vm":
                ok, result = self._start(request, inbox)
            elif action in ("destroy_vm", "reconcile"):
                ok, result = self._remove(request)
            else:
                ok, result = True, {"active_sandboxes": self._active(), "worker_image_sha256": WORKER_IMAGE_SHA256}
            _publish(self.root, request, ok=ok, **result)
        except Exception:
            # Never retry a lifecycle action and never persist exception details.
            _publish(self.root, request, ok=False, error_code="lifecycle_unknown")
        return True


def process_pending_requests(root: Path, controller: Lifecycle, store: SandboxStore) -> int:
    """Drain a bounded inbox snapshot. Caller holds the fixed broker lock."""
    from contextlib import closing
    from itertools import islice

    with (open_directory(root / "requests") as inbox,
          closing(sqlite3.connect(root / "state/broker.sqlite3", isolation_level=None)) as db):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        broker = _Broker(root, controller, store, db)
        # Directory.entries checks types of irrelevant files. We only need
        # canonical names; the subsequent handle supplies all security checks.
        with os.scandir(inbox.path) as entries:
            names = sorted(entry.name for entry in islice(entries, _MAX_SCAN) if _REQUEST.fullmatch(entry.name))
        processed = 0
        for name in names:
            if broker.process(inbox, name, name[:-5]):
                processed += 1
                if processed >= _MAX_PER_RUN:
                    break
        return processed


def main() -> int:
    if sys.platform != "win32" or sys.argv[1:] or not sys.flags.isolated:
        return 2
    try:
        if not _is_system() or _ROOT != _installed_root() or Path(sys.executable) != _ROOT / "python/python.exe":
            return 2
        exe = _environment(_ROOT)
        with _broker_lock(_ROOT / "state/broker.lock"):
            store = SandboxStore(_ROOT / "state/sandboxes.sqlite3")
            controller = HyperVSandboxController(
                HyperVConfig(_ROOT / WORKER_IMAGE_FILENAME, WORKER_IMAGE_SHA256, _ROOT / "sandboxes"),
                store, runner=ProtectedRunner(str(exe), timeout_seconds=90.0),
            )
            process_pending_requests(_ROOT, controller, store)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
