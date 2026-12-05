"""Unelevated client for the fixed Gate D1 lifecycle task."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import math
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from night_shifts.gate_b_files import open_directory
from night_shifts.models import SandboxRecord, SandboxSpec, SandboxStatus
from night_shifts.sandbox_broker_protocol import (
    INSTALL_NAME,
    MAX_RECEIPT_BYTES,
    TASK_NAME,
    SandboxBrokerError,
    decode_receipt,
    validate_iso_header,
    validate_request,
)


class BrokerOutcomeUnknown(SandboxBrokerError):
    def __init__(self, request_id: str, *, job_id: str | None = None) -> None:
        self.request_id = request_id
        self.job_id = job_id
        target = f"job {job_id}, " if job_id is not None else ""
        super().__init__(f"sandbox broker outcome unconfirmed ({target}request {request_id}); do not resubmit")


class BrokerRejected(SandboxBrokerError):
    def __init__(self, error_code: str) -> None:
        self.error_code = error_code
        super().__init__(f"sandbox broker rejected the operation: {error_code}")


def _program_files() -> Path:
    if sys.platform != "win32":
        raise SandboxBrokerError("the installed sandbox broker requires Windows")
    buffer = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x26, None, 0, buffer) != 0:
        raise SandboxBrokerError("Program Files path unavailable")
    return Path(buffer.value)


def _trigger() -> None:
    buffer = ctypes.create_unicode_buffer(260)
    count = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < count < len(buffer):
        raise OSError("Windows system directory unavailable")
    exe = Path(buffer.value) / "schtasks.exe"
    subprocess.run(
        [str(exe), "/Run", "/TN", TASK_NAME],
        check=True,
        capture_output=True,
        timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _sync_write(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _stage_media(source_path: Path, dest_path: Path, expected_sha256: str | None) -> str:
    path = source_path.absolute()
    digest = hashlib.sha256()
    with open_directory(path.parent) as parent, parent.file(path.name) as source:
        size = os.fstat(source.fileno()).st_size
        validate_iso_header(source, size)
        with dest_path.open("xb") as target:
            remaining = size
            while remaining:
                data = source.read(min(remaining, 1024 * 1024))
                if not data:
                    raise SandboxBrokerError("input ISO changed while staging")
                target.write(data)
                digest.update(data)
                remaining -= len(data)
            actual = digest.hexdigest()
            if source.read(1) or (expected_sha256 is not None and not hmac.compare_digest(expected_sha256, actual)):
                raise SandboxBrokerError("input ISO does not match the staged digest")
            target.flush()
            os.fsync(target.fileno())
    return actual


class SandboxBrokerClient:
    def __init__(self, root: Path | None = None, *, trigger_fn: Callable[[], None] | None = None,
                 poll_interval: float = 0.25, timeout_seconds: float = 660.0) -> None:
        if not math.isfinite(poll_interval) or not 0 < poll_interval <= 5:
            raise ValueError("poll_interval must be positive and at most 5 seconds")
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 900:
            raise ValueError("timeout_seconds must be positive and at most 900 seconds")
        self.root = root if root is not None else _program_files() / INSTALL_NAME
        self._trigger = trigger_fn or _trigger
        self.poll_interval = poll_interval
        self.timeout_seconds = timeout_seconds

    def is_installed(self) -> bool:
        return (self.root / "requests").is_dir() and (self.root / "receipts").is_dir()

    def _wait(self, request_id: str, action: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout_seconds
        trigger_after = 0.0
        filename = f"{request_id}.json"
        while time.monotonic() < deadline:
            try:
                path = self.root / "receipts" / filename
                with path.open("rb") as stream:
                    receipt = decode_receipt(stream.read(MAX_RECEIPT_BYTES + 1), expected_request_id=request_id,
                                             expected_action=action)
            except FileNotFoundError:
                pass
            except (OSError, SandboxBrokerError):
                raise BrokerOutcomeUnknown(request_id) from None
            else:
                return receipt
            now = time.monotonic()
            if now >= trigger_after:
                # This only wakes the task for the original immutable request.
                # Never publish another action to retry an unconfirmed outcome.
                try:
                    self._trigger()
                except (OSError, subprocess.SubprocessError):
                    pass
                trigger_after = time.monotonic() + 2.0
            time.sleep(min(self.poll_interval, max(0.0, deadline - time.monotonic())))
        raise BrokerOutcomeUnknown(request_id)

    def _submit(self, payload: dict[str, Any], *, iso_path: Path | None = None,
                expected_sha256: str | None = None) -> dict[str, Any]:
        if not self.is_installed():
            raise SandboxBrokerError("sandbox broker inbox or receipt directory is missing")
        request_id = uuid.uuid4().hex
        action = payload["action"]
        inbox = self.root / "requests"
        pending = inbox / f"{request_id}.tmp"
        media = inbox / f"{request_id}.iso"
        media_tmp = inbox / f"{request_id}.part"
        published = inbox / f"{request_id}.json"
        submitted, known = False, False
        try:
            if iso_path is not None:
                payload = {**payload, "iso_sha256": "0" * 64}
            request = validate_request({**payload, "request_id": request_id})
            if iso_path is not None:
                request["iso_sha256"] = _stage_media(iso_path, media_tmp, expected_sha256)
                media_tmp.rename(media)
            _sync_write(pending, json.dumps(request, sort_keys=True).encode("ascii"))
            pending.rename(published)
            submitted = True
            receipt = self._wait(request_id, action)
            if not receipt["ok"]:
                error = receipt["error_code"]
                if error == "lifecycle_unknown":
                    raise BrokerOutcomeUnknown(request_id)
                known = True
                raise BrokerRejected(error)
            known = True
            return receipt
        finally:
            # On uncertainty retain the origin request for operator diagnosis.
            # Only the unelevated publisher removes anything from the inbox.
            if not submitted or known:
                for path in (pending, media_tmp, published, media):
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def status(self) -> dict[str, Any]:
        return self._submit({"action": "status"})

    def start_vm(self, job_id: str, iso_path: Path, *, memory_mb: int = 4096, cpus: int = 2,
                 iso_sha256: str | None = None) -> dict[str, Any]:
        try:
            return self._submit({"action": "start_vm", "job_id": job_id, "memory_mb": memory_mb, "cpus": cpus},
                                iso_path=iso_path, expected_sha256=iso_sha256)
        except BrokerOutcomeUnknown as exc:
            raise BrokerOutcomeUnknown(exc.request_id, job_id=job_id) from None

    def destroy_vm(self, sandbox_id: str) -> dict[str, Any]:
        return self._submit({"action": "destroy_vm", "sandbox_id": sandbox_id})

    def reconcile(self, job_id: str) -> dict[str, Any]:
        return self._submit({"action": "reconcile", "job_id": job_id})


class BrokerWorkspaceController:
    """Gate B interface adapter; start_vm performs create and start in one request."""

    def __init__(self, client: SandboxBrokerClient) -> None:
        self.client = client
        self._vm_ids: dict[str, str] = {}

    def create(self, *, job_id: str, spec: SandboxSpec, input_iso: Path | None = None) -> SandboxRecord:
        if input_iso is None or spec.network_enabled or spec.disk_gb != 20:
            raise SandboxBrokerError("broker requires bounded offline ISO-backed workspace policy")
        receipt = self.client.start_vm(job_id, input_iso, memory_mb=spec.memory_mb, cpus=spec.cpu_count)
        sandbox_id = receipt["sandbox_id"]
        self._vm_ids[sandbox_id] = receipt["vm_id"]
        return SandboxRecord(job_id, "hyperv", spec, sandbox_id, f"night-shift-{sandbox_id}", SandboxStatus.STARTING)

    def start(self, sandbox: SandboxRecord) -> None:
        self.vm_id(sandbox)

    def vm_id(self, sandbox: SandboxRecord) -> str:
        value = self._vm_ids.get(sandbox.sandbox_id)
        if value is None or sandbox.external_id != f"night-shift-{sandbox.sandbox_id}":
            raise SandboxBrokerError("no start receipt for this sandbox")
        return value

    def destroy(self, sandbox: SandboxRecord) -> None:
        self.vm_id(sandbox)
        try:
            self.client.destroy_vm(sandbox.sandbox_id)
        except BrokerOutcomeUnknown as exc:
            raise BrokerOutcomeUnknown(exc.request_id, job_id=sandbox.job_id) from None
        del self._vm_ids[sandbox.sandbox_id]
