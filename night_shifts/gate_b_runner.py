"""Host-side Gate B2/B3/B4 workspace session runner over AF_HYPERV.

Orchestrates one disposable offline Hyper-V worker VM lifecycle:
1. Packages an approved B1 preview into a read-only ``NSWORKSPACE`` ISO (unelevated).
2. Creates and boots an offline VM with the ISO attached.
3. Connects via ``AF_HYPERV`` (``connect_hyperv_socket``) and verifies the guest
   ``hello`` receipt matches the host's approved ``preview_sha256``,
   ``manifest_sha256``, file count, and byte count.
4. Runs an optional caller session (Gate B4 smoke check or Gate C LLM executor).
5. Calls ``export_results`` over ``AF_HYPERV`` and writes a validated review
   bundle on Windows (never mounting any guest-written filesystem).
6. Sends ``shutdown`` and always destroys the VM, differencing disk, and temp ISO.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from night_shifts.backends.hyperv_socket import (
    FramedSocketTransport,
    HyperVSocketError,
    connect_hyperv_socket,
)
from night_shifts.gate_b_iso import build_input_iso
from night_shifts.gate_b_profile import Profile
from night_shifts.models import SandboxRecord, SandboxSpec


class GateBRunError(RuntimeError):
    """Raised when workspace boot verification, export, or cleanup fails."""


class WorkspaceControllerProtocol(Protocol):
    def create(
        self,
        *,
        job_id: str,
        spec: SandboxSpec,
        input_iso: Path | None = None,
    ) -> SandboxRecord: ...

    def start(self, sandbox: SandboxRecord) -> None: ...

    def vm_id(self, sandbox: SandboxRecord) -> str: ...

    def destroy(self, sandbox: SandboxRecord) -> None: ...


TransportFactory = Callable[[str], FramedSocketTransport]
SessionCallback = Callable[[FramedSocketTransport, dict[str, Any]], dict[str, Any] | None]


@dataclass(frozen=True)
class GateBRunResult:
    """Verified outcome of one offline workspace VM run."""

    job_id: str
    sandbox_id: str
    vm_id: str
    preview_sha256: str
    manifest_sha256: str
    total_files: int
    total_bytes: int
    guest_hello: dict[str, Any]
    session_output: dict[str, Any] | None
    review_dir: Path
    exported_sources: tuple[str, ...]
    destroyed: bool


def _safe_rel_path(rel_path: str) -> tuple[str, ...]:
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise GateBRunError(f"unsafe exported path: {rel_path!r}")
    parts = tuple(rel_path.split("/"))
    if any(p in ("", ".", "..", ".git") or "\x00" in p or ":" in p for p in parts):
        raise GateBRunError(f"disallowed component in exported path: {rel_path!r}")
    return parts


def write_review_bundle(
    review_dir: Path,
    *,
    job_id: str,
    preview_sha256: str,
    manifest_sha256: str,
    guest_hello: dict[str, Any],
    exported: dict[str, Any],
    session_output: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    """Validate and materialize guest-exported patches and changed files on Windows."""
    review_dir.mkdir(parents=True, exist_ok=False)
    sources = exported.get("sources")
    if not isinstance(sources, list):
        raise GateBRunError("guest export_results missing 'sources' list")

    exported_names: list[str] = []
    source_summaries: list[dict[str, Any]] = []

    for item in sources:
        if not isinstance(item, dict):
            raise GateBRunError("exported source entry must be an object")
        name = item.get("source")
        kind = item.get("kind")
        if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
            raise GateBRunError(f"invalid exported source name: {name!r}")
        exported_names.append(name)

        src_dir = review_dir / "sources" / name
        src_dir.mkdir(parents=True, exist_ok=True)

        if kind == "git":
            patch_text = item.get("patch", "")
            if not isinstance(patch_text, str):
                raise GateBRunError(f"invalid patch payload for {name!r}")
            patch_bytes = patch_text.encode("utf-8")
            expected_patch_sha = item.get("patch_sha256")
            if expected_patch_sha and hashlib.sha256(patch_bytes).hexdigest() != expected_patch_sha:
                raise GateBRunError(f"patch SHA-256 mismatch for {name!r}")
            patch_file = src_dir / "changes.patch"
            patch_file.write_bytes(patch_bytes)

            untracked_written: list[str] = []
            for entry in item.get("untracked_files", []):
                rel = _write_exported_file(src_dir / "untracked", entry)
                untracked_written.append(rel)

            source_summaries.append(
                {
                    "source": name,
                    "kind": "git",
                    "patch_file": str(patch_file.relative_to(review_dir).as_posix()),
                    "patch_bytes": len(patch_bytes),
                    "untracked_files": untracked_written,
                }
            )
        elif kind == "folder":
            changed_written: list[str] = []
            for entry in item.get("changed_files", []):
                rel = _write_exported_file(src_dir / "changed", entry)
                changed_written.append(rel)
            deleted = [
                "/".join(_safe_rel_path(p))
                for p in item.get("deleted_files", [])
            ]
            source_summaries.append(
                {
                    "source": name,
                    "kind": "folder",
                    "changed_files": changed_written,
                    "deleted_files": deleted,
                }
            )
        else:
            raise GateBRunError(f"unsupported exported source kind: {kind!r}")

    summary = {
        "job_id": job_id,
        "preview_sha256": preview_sha256,
        "manifest_sha256": manifest_sha256,
        "guest_hello": guest_hello,
        "session_output": session_output,
        "sources": source_summaries,
        "total_exported_bytes": exported.get("total_exported_bytes", 0),
    }
    (review_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return tuple(exported_names)


def _write_exported_file(root: Path, entry: dict[str, Any]) -> str:
    parts = _safe_rel_path(entry.get("path", ""))
    b64 = entry.get("content_b64")
    if not isinstance(b64, str):
        raise GateBRunError("exported file entry missing content_b64")
    data = base64.b64decode(b64.encode("ascii"), validate=True)
    expected_sha = entry.get("sha256")
    if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
        raise GateBRunError(f"exported file SHA-256 mismatch for {'/'.join(parts)!r}")
    dest = root.joinpath(*parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return "/".join(parts)


def run_workspace_session(
    *,
    profile: Profile,
    preview_path: Path,
    approved_preview_sha256: str,
    controller: WorkspaceControllerProtocol,
    review_dir: Path,
    spec: SandboxSpec | None = None,
    iso_dir: Path | None = None,
    transport_factory: TransportFactory | None = None,
    session_fn: SessionCallback | None = None,
    connect_timeout_seconds: float = 90.0,
    require_read_only_mount: bool = True,
) -> GateBRunResult:
    """Build input ISO, boot offline VM, verify guest receipt, export results, and destroy VM."""
    job_id = f"gate-b-{uuid.uuid4().hex[:12]}"
    sandbox_spec = spec or SandboxSpec(cpu_count=2, memory_mb=2048, disk_gb=20, network_enabled=False)
    if sandbox_spec.network_enabled:
        raise GateBRunError("Gate B workspace sessions must run with network_enabled=False")

    work_iso_dir = iso_dir or Path(tempfile.mkdtemp(prefix="ns-gateb-iso-"))
    work_iso_dir.mkdir(parents=True, exist_ok=True)
    iso_path = work_iso_dir / f"{job_id}.iso"

    iso_info = build_input_iso(profile, preview_path, approved_preview_sha256, iso_path)
    sandbox: SandboxRecord | None = None
    transport: FramedSocketTransport | None = None
    destroyed = False

    try:
        sandbox = controller.create(job_id=job_id, spec=sandbox_spec, input_iso=iso_path)
        vm_id = controller.vm_id(sandbox)
        controller.start(sandbox)

        if transport_factory is not None:
            transport = transport_factory(vm_id)
        else:
            transport = connect_hyperv_socket(vm_id, timeout_seconds=connect_timeout_seconds)

        hello_resp = transport.request_json({"op": "hello"}, timeout_seconds=30.0)
        if not hello_resp.get("ok"):
            raise GateBRunError(f"guest hello failed: {hello_resp.get('error')}")
        hello_data = hello_resp["data"]
        ws = hello_data.get("workspace", {})
        if ws.get("preview_sha256") != iso_info["preview_sha256"]:
            raise GateBRunError("guest preview_sha256 does not match approved preview")
        if ws.get("manifest_sha256") != iso_info["manifest_sha256"]:
            raise GateBRunError("guest manifest_sha256 does not match built ISO manifest")
        if ws.get("total_files") != iso_info["total_files"] or ws.get("total_bytes") != iso_info["total_bytes"]:
            raise GateBRunError("guest file/byte totals do not match built ISO")
        if require_read_only_mount and ws.get("read_only_verified") is not True:
            raise GateBRunError("guest did not confirm read-only mount of NSWORKSPACE")

        session_output = session_fn(transport, hello_data) if session_fn is not None else None

        exp_resp = transport.request_json({"op": "export_results"}, timeout_seconds=120.0)
        if not exp_resp.get("ok"):
            raise GateBRunError(f"guest export_results failed: {exp_resp.get('error')}")

        exported_names = write_review_bundle(
            review_dir,
            job_id=job_id,
            preview_sha256=iso_info["preview_sha256"],
            manifest_sha256=iso_info["manifest_sha256"],
            guest_hello=hello_data,
            exported=exp_resp["data"],
            session_output=session_output,
        )

        try:
            transport.request_json({"op": "shutdown"}, timeout_seconds=10.0)
        except HyperVSocketError:
            pass
    finally:
        if transport is not None:
            transport.close()
        if sandbox is not None:
            controller.destroy(sandbox)
            destroyed = True
        if iso_path.exists():
            try:
                os.unlink(iso_path)
            except OSError:
                pass
        if iso_dir is None:
            try:
                work_iso_dir.rmdir()
            except OSError:
                pass

    assert sandbox is not None
    return GateBRunResult(
        job_id=job_id,
        sandbox_id=sandbox.sandbox_id,
        vm_id=vm_id,
        preview_sha256=iso_info["preview_sha256"],
        manifest_sha256=iso_info["manifest_sha256"],
        total_files=iso_info["total_files"],
        total_bytes=iso_info["total_bytes"],
        guest_hello=hello_data,
        session_output=session_output,
        review_dir=review_dir,
        exported_sources=exported_names,
        destroyed=destroyed,
    )
