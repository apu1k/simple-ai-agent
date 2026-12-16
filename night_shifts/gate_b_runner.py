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
import re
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
from night_shifts.gate_b_profile import PreviewError, Profile, collisions_key, portable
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
_EXPORT_SHA = re.compile(r"[0-9a-f]{64}")
_EXPORT_BYTES = 12 * 1024 * 1024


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
    if any(p.casefold() == ".git" for p in parts):
        raise GateBRunError("disallowed component in exported path")
    try:
        portable(parts)
    except PreviewError:
        raise GateBRunError("disallowed component in exported path") from None
    return parts


def _export_digest(expected: object, data: bytes) -> bool:
    return (isinstance(expected, str) and _EXPORT_SHA.fullmatch(expected) is not None
            and hashlib.sha256(data).hexdigest() == expected)


def _export_list(raw: object) -> list[Any]:
    if not isinstance(raw, list) or len(raw) > 200_000:
        raise GateBRunError("invalid guest export list")
    return raw


def write_review_bundle(
    review_dir: Path,
    *,
    job_id: str,
    preview_sha256: str,
    manifest_sha256: str,
    guest_hello: dict[str, Any],
    exported: dict[str, Any],
    session_output: dict[str, Any] | None = None,
    expected_sources: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """Validate and materialize guest-exported patches and changed files on Windows."""
    review_dir.mkdir(parents=True, exist_ok=False)
    source_summaries, total = _write_export_sources(review_dir, exported, expected_sources=expected_sources)
    summary = {
        "job_id": job_id,
        "preview_sha256": preview_sha256,
        "manifest_sha256": manifest_sha256,
        "guest_hello": guest_hello,
        "session_output": session_output,
        "sources": source_summaries,
        "total_exported_bytes": total,
    }
    (review_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return tuple(item["source"] for item in source_summaries)


def _write_export_sources(
    review_dir: Path, exported: dict[str, Any], *, expected_sources: dict[str, str] | None = None,
    sync_payloads: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Materialize validated guest payloads in a fresh host staging directory."""
    sources = _export_list(exported.get("sources"))
    if len(sources) > 32:
        raise GateBRunError("too many exported sources")

    exported_names: list[str] = []
    source_summaries: list[dict[str, Any]] = []
    total = 0

    for item in sources:
        if not isinstance(item, dict):
            raise GateBRunError("exported source entry must be an object")
        name = item.get("source")
        kind = item.get("kind")
        if (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name)
                or name in exported_names):
            raise GateBRunError("invalid or duplicate exported source name")
        _safe_rel_path(name)
        if expected_sources is not None and (name not in expected_sources or expected_sources[name] != kind):
            raise GateBRunError("guest exported a source that was not approved for writing")
        exported_names.append(name)

        src_dir = review_dir / "sources" / name
        src_dir.mkdir(parents=True, exist_ok=False)
        seen_paths: dict[str, str] = {}

        if kind == "git":
            patch_text = item.get("patch", "")
            if not isinstance(patch_text, str):
                raise GateBRunError(f"invalid patch payload for {name!r}")
            patch_bytes = patch_text.encode("utf-8")
            if not _export_digest(item.get("patch_sha256"), patch_bytes):
                raise GateBRunError(f"patch SHA-256 mismatch for {name!r}")
            total += len(patch_bytes)
            if total > _EXPORT_BYTES:
                raise GateBRunError("guest export exceeds byte budget")
            patch_file = src_dir / "changes.patch"
            _write_payload(patch_file, patch_bytes, sync=sync_payloads)

            untracked_written: list[str] = []
            for entry in _export_list(item.get("untracked_files", [])):
                rel, size = _write_exported_file(
                    src_dir / "untracked", entry, seen_paths, _EXPORT_BYTES - total, sync=sync_payloads,
                )
                total += size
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
            for entry in _export_list(item.get("changed_files", [])):
                rel, size = _write_exported_file(
                    src_dir / "changed", entry, seen_paths, _EXPORT_BYTES - total, sync=sync_payloads,
                )
                total += size
                changed_written.append(rel)
            deleted = ["/".join(_safe_rel_path(p)) for p in _export_list(item.get("deleted_files", []))]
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

    if expected_sources is not None and set(exported_names) != set(expected_sources):
        raise GateBRunError("guest export is missing approved writable sources")
    if type(exported.get("total_exported_bytes")) is not int or exported["total_exported_bytes"] != total:
        raise GateBRunError("guest export byte count does not match decoded content")

    return source_summaries, total


def _write_payload(path: Path, data: bytes, *, sync: bool) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        if sync:
            stream.flush()
            os.fsync(stream.fileno())


def _write_exported_file(
    root: Path, entry: object, seen: dict[str, str], remaining: int, *, sync: bool = False,
) -> tuple[str, int]:
    if not isinstance(entry, dict):
        raise GateBRunError("invalid exported file entry")
    parts = _safe_rel_path(entry.get("path", ""))
    rel = "/".join(parts)
    for n in range(1, len(parts) + 1):
        prefix = "/".join(parts[:n])
        previous = seen.setdefault(collisions_key(prefix), prefix)
        if previous != prefix:
            raise GateBRunError("colliding paths in guest export")
    b64, size = entry.get("content_b64"), entry.get("size")
    if (type(size) is not int or not 0 <= size <= remaining
            or not isinstance(b64, str) or len(b64) != 4 * ((size + 2) // 3)):
        raise GateBRunError("invalid exported file size or base64 payload")
    try:
        data = base64.b64decode(b64, validate=True)
    except ValueError as exc:
        raise GateBRunError("invalid exported base64 payload") from exc
    if len(data) != size or not _export_digest(entry.get("sha256"), data):
        raise GateBRunError("exported file size or SHA-256 mismatch")
    dest = root.joinpath(*parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _write_payload(dest, data, sync=sync)
    return rel, size


def _replace_review(staged: Path, review: Path) -> None:
    if not review.is_dir() or review.resolve() != review:
        raise GateBRunError("unsafe existing review directory")
    sources = review / "sources"
    backup = staged.parent / "previous-sources"
    had_sources = os.path.lexists(sources)
    if had_sources:
        sources.rename(backup)
    installed = False
    try:
        if (staged / "sources").exists():
            (staged / "sources").rename(sources)
            installed = True
        os.replace(staged / "summary.json", review / "summary.json")
    except OSError:
        if installed:
            sources.rename(staged / "sources")
        if had_sources:
            backup.rename(sources)
        raise


def run_attached_workspace_session(
    *,
    job_id: str,
    sandbox_id: str,
    vm_id: str,
    profile: Profile,
    iso_info: dict[str, Any],
    review_dir: Path,
    transport_factory: TransportFactory | None = None,
    session_fn: SessionCallback | None = None,
    connect_timeout_seconds: float = 90.0,
    require_read_only_mount: bool = True,
    allow_existing_review: bool = False,
) -> GateBRunResult:
    """Connect to an already-booted offline VM, verify hello, run session, export review, and shut down."""
    transport: FramedSocketTransport | None = None
    try:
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

        advertised = ws.get("sources")
        approved_sources = [(src.name, src.kind, src.access) for src in profile.sources]
        if (not isinstance(advertised, list) or not all(isinstance(item, dict) for item in advertised)
                or [(item.get("name"), item.get("kind"), item.get("access")) for item in advertised]
                != approved_sources):
            raise GateBRunError("guest workspace sources do not match the approved profile")

        session_output = session_fn(transport, hello_data) if session_fn is not None else None

        exp_resp = transport.request_json({"op": "export_results"}, timeout_seconds=120.0)
        if not exp_resp.get("ok"):
            raise GateBRunError(f"guest export_results failed: {exp_resp.get('error')}")

        bundle_args = {
            "job_id": job_id,
            "preview_sha256": iso_info["preview_sha256"],
            "manifest_sha256": iso_info["manifest_sha256"],
            "guest_hello": hello_data,
            "exported": exp_resp["data"],
            "session_output": session_output,
            "expected_sources": {src.name: src.kind for src in profile.sources if src.access == "writable"},
        }
        if allow_existing_review:
            # Stage the complete review before publishing it. The checkpoint
            # tree (if any) is independent of the review's summary and sources.
            review_dir.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".review-", dir=review_dir.parent) as stage:
                staged = Path(stage) / "bundle"
                exported_names = write_review_bundle(staged, **bundle_args)
                if not review_dir.exists():
                    staged.rename(review_dir)
                else:
                    _replace_review(staged, review_dir)
        else:
            exported_names = write_review_bundle(review_dir, **bundle_args)

        try:
            transport.request_json({"op": "shutdown"}, timeout_seconds=10.0)
        except HyperVSocketError:
            pass
    finally:
        if transport is not None:
            transport.close()

    return GateBRunResult(
        job_id=job_id,
        sandbox_id=sandbox_id,
        vm_id=vm_id,
        preview_sha256=iso_info["preview_sha256"],
        manifest_sha256=iso_info["manifest_sha256"],
        total_files=iso_info["total_files"],
        total_bytes=iso_info["total_bytes"],
        guest_hello=hello_data,
        session_output=session_output,
        review_dir=review_dir,
        exported_sources=exported_names,
        destroyed=False,
    )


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
    destroyed = False

    try:
        sandbox = controller.create(job_id=job_id, spec=sandbox_spec, input_iso=iso_path)
        vm_id = controller.vm_id(sandbox)
        controller.start(sandbox)

        attached = run_attached_workspace_session(
            job_id=job_id,
            sandbox_id=sandbox.sandbox_id,
            vm_id=vm_id,
            profile=profile,
            iso_info=iso_info,
            review_dir=review_dir,
            transport_factory=transport_factory,
            session_fn=session_fn,
            connect_timeout_seconds=connect_timeout_seconds,
            require_read_only_mount=require_read_only_mount,
        )
    finally:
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

    return GateBRunResult(
        job_id=attached.job_id,
        sandbox_id=attached.sandbox_id,
        vm_id=attached.vm_id,
        preview_sha256=attached.preview_sha256,
        manifest_sha256=attached.manifest_sha256,
        total_files=attached.total_files,
        total_bytes=attached.total_bytes,
        guest_hello=attached.guest_hello,
        session_output=attached.session_output,
        review_dir=attached.review_dir,
        exported_sources=attached.exported_sources,
        destroyed=destroyed,
    )
