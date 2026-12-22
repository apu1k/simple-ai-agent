"""Unelevated supervisor for previously approved sandbox jobs."""

from __future__ import annotations

import argparse
import hmac
import inspect
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from editing.model import validate_worker_model_settings
from llm.base import LLMClient
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_iso import build_frozen_input_iso, build_input_iso
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import Profile, parse_profile, requires_snapshot
from night_shifts.gate_b_runner import TransportFactory, run_attached_workspace_session
from night_shifts.gate_b_stage import load_sealed_workspace
from night_shifts.gate_c_agent import GateCError, GateCProgress, make_gate_c_session
from night_shifts.gate_c_live import (
    _check_output_paths,
    _reject_elevated_host,
    _source_paths,
    _task,
)
from night_shifts.sandbox_broker_client import (
    BrokerOutcomeUnknown,
    BrokerRejected,
    SandboxBrokerClient,
)
from night_shifts.sandbox_checkpoints import (
    WindowsSleepInhibitor,
    check_free_disk_bytes,
    cleanup_guest_temp,
    create_guest_wip_snapshot,
    load_latest_checkpoint,
    replay_checkpoint_into_guest,
    save_epoch_checkpoint,
    verify_export_sources,
)
from night_shifts.sandbox_queue import (
    LIMIT_PAUSE_REASONS,
    PAUSE_SESSION_STATUSES,
    ApprovedSandboxJob,
    SandboxJob,
    SandboxLimits,
    SandboxQueue,
    SandboxQueueError,
    TerminalCleanup,
    TerminalStatus,
    _validate_capacity,
)
from night_shifts.sandbox_retention import MIN_KEEP_FINISHED, prune_finished_runs
from night_shifts.sandbox_watcher import (
    SandboxWatcherHook,
    collect_review_diff,
    create_sandbox_watcher_hook,
    write_quarantine_bundle,
)
from runtime.state import ModelSettings

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_RELOAD_MARKER = Path("logs/runtime-reload.generation")


class _SupervisorGeneration:
    """Watch this process's project sources and the managed runtime reload marker."""

    def __init__(self, root: Path) -> None:
        self.root = root
        marker = root / _RELOAD_MARKER
        self.signatures = {marker: self._signature(marker)}
        self.seen: set[str] = set()
        self._observe_imports()

    @staticmethod
    def _signature(path: Path) -> tuple[int, ...] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _observe_imports(self) -> None:
        for module in sys.modules.copy().values():
            file = getattr(module, "__file__", None)
            if not isinstance(file, str) or not file.endswith(".py") or file in self.seen:
                continue
            self.seen.add(file)
            path = Path(os.path.abspath(file))
            if path.is_relative_to(self.root) and not path.relative_to(self.root).parts[0].startswith("."):
                self.signatures.setdefault(path, self._signature(path))

    def changed(self) -> bool:
        self._observe_imports()  # Include lazily imported providers on subsequent polls.
        return any(self._signature(path) != signature for path, signature in self.signatures.items())


def spawn_supervisor(
    db_path: Path, *, max_concurrent: int, max_total_memory_mb: int, max_total_cpus: int,
    exit_on_cleanup_hold: bool,
) -> None:
    """Start a fresh interpreter; the queue lock arbitrates concurrent launches."""
    executable = Path(sys.executable)
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        if executable.name.casefold() == "python.exe" and executable.with_name("pythonw.exe").is_file():
            executable = executable.with_name("pythonw.exe")
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    command = [str(executable), "-E", "-m", "night_shifts.sandbox_runner", "--db-path", str(db_path), "serve",
               "--max-concurrent", str(max_concurrent), "--max-total-memory-mb", str(max_total_memory_mb),
               "--max-total-cpus", str(max_total_cpus)]
    if exit_on_cleanup_hold:
        command.append("--exit-on-cleanup-hold")
    subprocess.Popen(command, cwd=_PROJECT_ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, **options)


def default_queue_db_path() -> Path:
    value = os.environ.get('AI_AGENT_SANDBOX_QUEUE_DB') or r'D:\NightShift\sandbox_queue.sqlite3'
    return Path(value).expanduser().resolve()


class RunnerBroker(Protocol):
    def start_vm(self, job_id: str, iso_path: Path, *, memory_mb: int, cpus: int,
                 iso_sha256: str) -> dict[str, Any]: ...

    def destroy_vm(self, sandbox_id: str) -> dict[str, Any]: ...

    def reconcile(self, job_id: str) -> dict[str, Any]: ...


ClientFactory = Callable[[str, str], LLMClient]
_RunStatus = TerminalStatus | Literal["paused"]


def _broker_job_id(job: SandboxJob) -> str:
    # The broker permanently fences a registered job ID, even after destroy.
    # Reconcile must target the same attempt ID if the resumed VM is uncertain.
    return f"{job.job_id}-r{job.resume_count}" if job.resume_count else job.job_id


class _DiskPause(RuntimeError):
    """Unwind an epoch callback after saving its checkpoint on low disk space."""


class _CheckpointSafetyHalt(RuntimeError):
    """Abort publication after the watcher halts the job."""


def _broker_storage_root(broker: RunnerBroker) -> Path | None:
    # The broker's config and VM storage directories are SYSTEM-only.
    # With a split deployment, the operator can name the VM volume separately
    # from the (always checked) runs/work volumes, without needing elevation.
    override = os.environ.get("AI_AGENT_SANDBOX_STORAGE_ROOT")
    if override:
        path = Path(override).expanduser().absolute()
    elif isinstance(broker, SandboxBrokerClient):
        path = broker.root
    else:
        return None
    return Path(path.anchor) if sys.platform == "win32" else path


def _configure_worker_client(client: LLMClient, model_settings: dict[str, Any] | None) -> LLMClient:
    configure = getattr(client, "configure_model_settings", None)
    if model_settings and callable(configure):
        configure(ModelSettings(**validate_worker_model_settings(model_settings)))
    return client


def _provider_client(provider: str, model: str, model_settings: dict[str, Any] | None = None) -> LLMClient:
    from llm.providers import PROVIDERS, create_llm_client

    config = PROVIDERS.get(provider)
    if config is None:
        raise ValueError("requested provider is not configured")
    return _configure_worker_client(create_llm_client(config, model), model_settings)


@contextmanager
def _supervisor_lock(path: Path) -> Iterator[None]:
    # Stable file/byte; never delete it or allow an expired DB lease to break it.
    # An OS releases the lock if the actual runner process exits.
    with path.open("a+b") as stream:
        try:
            if sys.platform == "win32":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SandboxQueueError("this queue already has an active supervisor or is unavailable") from None
        yield


def _verified_preview(profile: Profile, approved: str, *, allow_sensitive_names: bool = False) -> dict[str, Any]:
    preview = build_preview(profile)
    if not hmac.compare_digest(str(preview["preview_sha256"]), approved):
        raise SandboxQueueError("workspace differs from the approved preview")
    sources = preview.get("sources")
    if not isinstance(sources, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("sensitive_name_warnings"), list)
        or (item["sensitive_name_warnings"] and not allow_sensitive_names) for item in sources
    ):
        raise SandboxQueueError("approved preview still contains credential-like names or invalid source metadata")
    return preview


class _Lease:
    def __init__(self, queue: SandboxQueue, job: SandboxJob, runner_id: str, seconds: int) -> None:
        self.queue, self.job, self.runner_id, self.seconds = queue, job, runner_id, seconds
        self.stop = threading.Event()
        self.lost = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, name="sandbox-lease", daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join()

    def _heartbeat(self) -> None:
        while not self.stop.wait(min(5.0, self.seconds / 3)):
            try:
                self.queue.renew_lease(self.job.job_id, self.runner_id, lease_seconds=self.seconds)
            except Exception:  # noqa: BLE001 - any failed heartbeat stops new work
                self.lost.set()
                return

    def cancellation_requested(self) -> bool:
        if self.lost.is_set():
            raise SandboxQueueError("heartbeat lost; stopping before the next tool or model call")
        return self.queue.is_cancellation_requested(self.job.job_id, self.runner_id)

    def progress(self, progress: GateCProgress) -> None:
        self.queue.renew_lease(
            self.job.job_id, self.runner_id, lease_seconds=self.seconds, steps=progress["steps"],
            tool_calls=progress["tool_calls"], compactions=progress["compactions"],
            estimated_cost_usd=progress.get("estimated_cost_usd"), epoch=progress.get("epoch"),
        )


class SandboxRunner:
    def __init__(self, queue: SandboxQueue, *, broker: RunnerBroker, client_factory: ClientFactory = _provider_client,
                 transport_factory: TransportFactory | None = None,
                 poll_interval: float = 2.0, lease_seconds: int = 120, runner_id: str | None = None,
                 max_concurrent: int = 1, max_total_memory_mb: int = 16384, max_total_cpus: int = 8,
                 watcher_factory: Callable[..., SandboxWatcherHook | None] | None = create_sandbox_watcher_hook) -> None:
        if not 0 < poll_interval <= 60 or type(lease_seconds) is not int or not 3 <= lease_seconds <= 3600:
            raise ValueError("invalid poll interval or supervisor lease")
        _validate_capacity(max_concurrent, max_total_memory_mb, max_total_cpus)
        self.max_concurrent = max_concurrent
        self.max_total_memory_mb, self.max_total_cpus = max_total_memory_mb, max_total_cpus
        self._claim_lock = threading.Lock()
        self._retention_lock = threading.Lock()
        self._retry_after = 0.0
        self.queue, self.broker = queue, broker
        self.client_factory, self.transport_factory = client_factory, transport_factory
        self.watcher_factory = watcher_factory
        self.poll_interval, self.lease_seconds = poll_interval, lease_seconds
        self.runner_id = runner_id or f"pid-{os.getpid()}-{uuid.uuid4().hex}"
        self.lock_file = queue.path.resolve().with_name(queue.path.name + ".runner.lock")

    def _run_job(self, job: SandboxJob, lease: _Lease) -> tuple[_RunStatus, TerminalCleanup, str | None, str | None]:
        request = job.request
        status: _RunStatus = "failed"
        cleanup: TerminalCleanup = "cleaned"
        session_status = None
        error_code: str | None = "workspace_validation_failed"
        sandbox_id = None
        watcher: SandboxWatcherHook | None = None
        halt_recorded = False
        halt_details: dict[str, Any] | None = None
        pause_review_flushed = False

        def record_halt(details: dict[str, Any] | None = None) -> None:
            nonlocal halt_recorded, halt_details, status, session_status, error_code
            if not halt_recorded:
                self.queue.record_safety_halt(job.job_id, self.runner_id)
                halt_recorded = True
            if details is not None:
                halt_details = details
            status, session_status, error_code = "failed", "safety_halted", "safety_watcher_halted"

        def halt_requested() -> bool:
            if not halt_recorded and watcher is not None and watcher.halt_requested():
                record_halt()
            return halt_recorded

        def on_turn(turn: dict[str, Any]) -> None:
            nonlocal pause_review_flushed
            assert watcher is not None
            pause_review_flushed = False
            watcher.on_turn(turn)

        def flush_safety_review() -> bool:
            nonlocal pause_review_flushed
            if watcher is not None and not pause_review_flushed and not halt_requested():
                flush = getattr(watcher, "flush_transcript", None)
                # Older injected hooks expose only finalize_review.
                details = (flush() if callable(flush) else watcher.finalize_review(
                    review_dir=review, diff_text="", changed_files=[],
                ))
                pause_review_flushed = True
                if details is not None:
                    record_halt(details)
            return halt_requested()

        try:
            if lease.cancellation_requested():
                return "cancelled", "cleaned", None, None
            profile = parse_profile(request.profile_json.encode("ascii"))
            work, review = request.work_root.resolve(), request.review_dir.resolve()
            frozen = None
            if requires_snapshot(profile):
                if (request.snapshot_dir is None or request.snapshot_manifest_sha256 is None
                        or work != request.work_root or review != request.review_dir):
                    raise SandboxQueueError("missing frozen snapshot or unsafe run directory")
                frozen = load_sealed_workspace(request.snapshot_dir, profile, request.preview_sha256,
                                               request.snapshot_manifest_sha256)
            else:
                _check_output_paths(_source_paths(profile), work, review)
            if os.path.lexists(request.review_dir) and (review != request.review_dir or not review.is_dir()):
                raise SandboxQueueError("unsafe review directory")
            error_code = "checkpoint_load_failed"
            checkpoint = load_latest_checkpoint(review)
            if review.exists() and not job.resume_count and checkpoint is None:
                raise SandboxQueueError("review directory already exists")
            writable = {source.name: source.kind for source in profile.sources if source.access == "writable"}
            if checkpoint is not None and checkpoint["exported"] is not None:
                verify_export_sources(checkpoint["exported"], writable)
            error_code = "workspace_validation_failed"
            if frozen is None:
                preview = _verified_preview(profile, request.preview_sha256, allow_sensitive_names=request.allow_sensitive_names)
            error_code = "disk_guard_failed"
            storage = _broker_storage_root(self.broker)
            disk_paths = {work, review}
            if storage is not None:
                disk_paths.add(storage)

            def disk_has_space() -> bool:
                return all(check_free_disk_bytes(path)[0] for path in disk_paths)

            if not disk_has_space():
                return "paused", "cleaned", "paused_disk_low", None
            work.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=f"{job.job_id}-", dir=work, ignore_cleanup_errors=True) as name:
                root = Path(name)
                iso_path = root / "workspace.iso"
                error_code = "workspace_staging_failed"
                if frozen is not None:
                    iso_info = build_frozen_input_iso(frozen, iso_path)
                else:
                    preview_path = root / "preview.json"
                    preview_path.write_bytes(canonical(preview))
                    iso_info = build_input_iso(profile, preview_path, request.preview_sha256, iso_path)
                if lease.cancellation_requested():
                    return "cancelled", "cleaned", None, None
                limits = request.limits
                error_code = "provider_initialization_failed"
                # Injected factories keep the original two-argument contract.
                client = _configure_worker_client(self.client_factory(request.provider, request.model), request.model_settings)
                if self.watcher_factory is not None:
                    try:
                        watcher = self.watcher_factory(
                            job_id=job.job_id,
                            task_prompt=request.task_prompt,
                            watched_model=request.model,
                            review_dir=review,
                        )
                    except Exception:  # noqa: BLE001
                        watcher = None
                generation = checkpoint["epoch"] if checkpoint is not None else 0
                initial_checkpoint = None
                if checkpoint is not None or job.estimated_cost_usd or job.epoch:
                    initial_checkpoint = dict(checkpoint["metadata"]) if checkpoint is not None else {}
                    # The SQLite heartbeat can be newer than the last exported tree.
                    # Restore the tree/step from disk, but never bill that interval twice
                    # or forget any spend already recorded by the lease.
                    saved_working = initial_checkpoint.get("working_checkpoint")
                    saved_epoch = initial_checkpoint.get("epoch", (saved_working or {}).get("epoch", generation))
                    initial_checkpoint["epoch"] = max(job.epoch, saved_epoch)
                    initial_checkpoint["estimated_cost_usd"] = max(
                        job.estimated_cost_usd, initial_checkpoint.get("estimated_cost_usd", 0.0),
                    )
                    initial_checkpoint.pop("wip_ref", None)
                    if saved_working is not None:
                        # Only the exported tree is replayed; Git refs live in the old VM.
                        initial_checkpoint["working_checkpoint"] = {k: v for k, v in saved_working.items() if k != "wip_ref"}
                milestone_epoch = initial_checkpoint["epoch"] if initial_checkpoint is not None else 0
                wip_refs: dict[str, str] = {}
                writable_git = [name for name, kind in writable.items() if kind == "git"]
                disk_low = False
                active_transport: FramedSocketTransport | None = None
                checkpoint_failed = False

                def on_epoch_checkpoint(metadata: dict[str, Any]) -> dict[str, str] | None:
                    nonlocal generation, milestone_epoch, disk_low, checkpoint_failed, error_code
                    assert active_transport is not None
                    error_code = "checkpoint_save_failed"
                    checkpoint_failed = True
                    cancelled = lease.cancellation_requested()  # Verify the lease before publishing.
                    metadata = metadata.copy()
                    epoch = metadata["epoch"]
                    if epoch > milestone_epoch and not cancelled:
                        milestone_epoch = epoch
                        wip_refs.update(create_guest_wip_snapshot(active_transport, writable_git, epoch=epoch))
                        if epoch % 4 == 0 and not lease.cancellation_requested():
                            metadata["temp_cleanup"] = cleanup_guest_temp(active_transport)
                    if wip_refs:
                        metadata["wip_ref"] = wip_refs.copy()
                        if metadata.get("working_checkpoint") is not None:
                            metadata["working_checkpoint"] = {**metadata["working_checkpoint"], "wip_ref": wip_refs.copy()}
                    exported = active_transport.request_json({"op": "export_results"}, timeout_seconds=120.0)
                    if not exported.get("ok"):
                        raise SandboxQueueError("checkpoint export failed")
                    verify_export_sources(exported["data"], writable)
                    def guard_checkpoint() -> None:
                        nonlocal disk_low
                        disk_low = disk_low or not disk_has_space()
                        if halt_requested() or (disk_low and flush_safety_review()):
                            raise _CheckpointSafetyHalt

                    try:
                        guard_checkpoint()
                        # Staging can itself cross the disk floor. Flush any trailing
                        # review before advancing latest.json, including in that case.
                        save_epoch_checkpoint(review, epoch=generation + 1, metadata=metadata,
                                              exported=exported["data"], before_publish=guard_checkpoint)
                    except _CheckpointSafetyHalt:
                        checkpoint_failed = False
                        return None
                    generation += 1
                    checkpoint_failed = False
                    error_code = "workspace_session_failed"
                    if disk_low:
                        raise _DiskPause
                    return wip_refs.copy()

                def stop_requested() -> bool:
                    return lease.cancellation_requested() or disk_low or checkpoint_failed

                optional = {
                    "compact_every_steps": limits.compact_every_steps,
                    "max_cost_usd": limits.max_cost_usd,
                    "max_stalled_epochs": limits.max_stalled_epochs,
                    "initial_checkpoint": initial_checkpoint,
                    "verify_command": limits.verify_command,
                    "verify_source": limits.verify_source,
                    "on_epoch_checkpoint": on_epoch_checkpoint,
                    "read_steering_notes": lambda cursor: self.queue.read_steering_notes(job.job_id, cursor),
                    "flush_safety_review": flush_safety_review,
                    "model_name": request.model,
                }
                supported = inspect.signature(make_gate_c_session).parameters
                if limits.max_cost_usd and "max_cost_usd" not in supported:
                    error_code = "gate_c_budget_unsupported"
                    raise SandboxQueueError("installed Gate C cannot enforce the approved budget")
                if limits.verify_command and not {"verify_command", "verify_source"} <= supported.keys():
                    error_code = "gate_c_verification_unsupported"
                    raise SandboxQueueError("installed Gate C cannot run the approved verification command")
                session = make_gate_c_session(
                    client=client, task_prompt=request.task_prompt,
                    max_steps=limits.max_steps, max_tool_calls=limits.max_tool_calls,
                    deadline_seconds=limits.deadline_seconds, compact_trigger_bytes=limits.compact_trigger_bytes,
                    keep_recent_steps=limits.keep_recent_steps, cancellation_requested=stop_requested,
                    on_progress=lease.progress, policy=request.policy,
                    on_turn=on_turn if watcher is not None else None,
                    halt_requested=halt_requested if watcher is not None else None,
                    **{key: value for key, value in optional.items() if key in supported},
                )

                def run_session(transport: FramedSocketTransport, hello: dict[str, Any]) -> dict[str, Any] | None:
                    nonlocal active_transport, error_code
                    active_transport = transport
                    try:
                        if checkpoint is not None:
                            error_code = "checkpoint_replay_failed"
                            replay_checkpoint_into_guest(transport, checkpoint)
                            error_code = "workspace_session_failed"
                        output = session(transport, hello)
                    except (_DiskPause, GateCError):
                        if not disk_low:
                            raise
                        output = None
                    finally:
                        active_transport = None
                        halt_requested()
                    output_status = (output or {}).get("status")
                    if output_status == "safety_halted":
                        record_halt()
                    elif disk_low or output_status in PAUSE_SESSION_STATUSES or output_status in LIMIT_PAUSE_REASONS:
                        flush_safety_review()
                    if halt_recorded:
                        return {**(output or {}), "status": "safety_halted"}
                    if checkpoint_failed:
                        raise SandboxQueueError("checkpoint could not be saved")
                    if disk_low:
                        return {**(output or {}), "status": "paused_disk_low"}
                    return output

                if lease.cancellation_requested():
                    return "cancelled", "cleaned", None, None
                error_code = "vm_start_unconfirmed"
                cleanup = "unknown"
                try:
                    started = self.broker.start_vm(_broker_job_id(job), iso_path, memory_mb=limits.memory_mb,
                                                   cpus=limits.cpus, iso_sha256=iso_info["iso_sha256"])
                except BrokerRejected as exc:
                    if exc.error_code in {"invalid_media", "broker_busy"}:
                        cleanup = "cleaned"  # This request did not start a VM.
                    error_code = exc.error_code
                    raise
                sandbox_id = started["sandbox_id"]
                vm_id = started["vm_id"]
                self.queue.mark_running(job.job_id, self.runner_id, sandbox_id=sandbox_id, vm_id=vm_id)
                error_code = "workspace_session_failed"
                result = run_attached_workspace_session(
                    job_id=job.job_id, sandbox_id=sandbox_id, vm_id=vm_id, profile=profile, iso_info=iso_info,
                    review_dir=review, transport_factory=self.transport_factory, session_fn=run_session,
                    allow_existing_review=True,
                )
                output = result.session_output or {}
                session_status = output.get("status")
                if session_status == "safety_halted" or halt_requested():
                    record_halt()
                elif session_status == "completed":
                    final_halt = None
                    if watcher is not None:
                        diff_text, changed_files = collect_review_diff(review)
                        final_halt = watcher.finalize_review(
                            review_dir=review,
                            diff_text=diff_text,
                            changed_files=changed_files,
                        )
                    if final_halt is not None:
                        record_halt(final_halt)
                    elif not halt_requested():
                        status, error_code = "completed", None
                elif session_status in PAUSE_SESSION_STATUSES or session_status in LIMIT_PAUSE_REASONS:
                    session_status = LIMIT_PAUSE_REASONS.get(session_status, session_status)
                    status, error_code = "paused", None
                elif session_status == "cancelled":
                    status, error_code = "cancelled", None
                else:
                    error_code = "model_session_incomplete"
        except GateCError as exc:
            # Record only fixed allowlisted error codes, never raw provider/guest payloads.
            if exc.error_code in {
                "provider_rate_limited",
                "provider_timeout",
                "provider_connection_error",
                "provider_api_error",
                "workspace_session_failed",
            }:
                error_code = exc.error_code
        except Exception:  # noqa: BLE001, S110
            # Neither provider exceptions nor guest-derived error text belong in SQLite.
            pass
        finally:
            if watcher is not None:
                try:
                    watcher.close()
                except Exception:  # noqa: BLE001, S110 - cleanup must continue even if the watcher fails
                    pass
            try:
                # Closing also waits for already-scheduled reviews on error paths.
                if halt_requested():
                    write_quarantine_bundle(
                        review, job_id=job.job_id, task_prompt=request.task_prompt, watched_model=request.model,
                        halt_details=halt_details or (watcher.halt_details() if watcher is not None else None) or {
                            "verdict": {"verdict": "halt", "summary": "Halted by safety watcher."},
                        },
                        turns=watcher.uncompacted_turns() if watcher is not None else [],
                    )
            except Exception:  # noqa: BLE001, S110 - the queue marker, not the artifact, fences the job
                pass
            if sandbox_id is not None:
                try:
                    self.broker.destroy_vm(sandbox_id)
                    cleanup = "cleaned"
                except BrokerOutcomeUnknown:
                    cleanup, error_code = "unknown", "vm_cleanup_unconfirmed"
                except Exception:  # noqa: BLE001 - any unverified cleanup places a hold
                    cleanup, error_code = "cleanup_failed", "vm_cleanup_failed"
        if cleanup != "cleaned" and status in ("completed", "paused"):
            status = "failed"
        return status, cleanup, session_status, error_code

    def _claim(self) -> SandboxJob | None:
        with self._claim_lock:
            if time.monotonic() < self._retry_after:
                return None
            return self.queue.claim_next_job(
                self.runner_id, lease_seconds=self.lease_seconds, max_concurrent=self.max_concurrent,
                max_total_memory_mb=self.max_total_memory_mb, max_total_cpus=self.max_total_cpus,
            )

    def _execute(self, job: SandboxJob) -> SandboxJob:
        with WindowsSleepInhibitor(), _Lease(self.queue, job, self.runner_id, self.lease_seconds) as lease:
            status, cleanup, session_status, code = self._run_job(job, lease)
        if self.max_concurrent > 1 and code == "broker_busy" and cleanup == "cleaned":
            with self._claim_lock:
                # Prevent a hot retry loop against the legacy single-slot broker.
                self._retry_after = time.monotonic() + self.poll_interval
                return self.queue.requeue_busy_job(job.job_id, self.runner_id)
        if status == "paused":
            assert session_status is not None
            return self.queue.pause_job(job.job_id, self.runner_id, cleanup_status=cleanup,
                                        session_status=session_status, error_code=code)
        completed = self.queue.complete_job(job.job_id, self.runner_id, status=status, cleanup_status=cleanup,
                                            session_status=session_status, error_code=code)
        try:
            review = job.request.review_dir
            if completed.status in ("completed", "failed", "cancelled") and (
                review.name == "review" and review.parent.name == job.job_id
            ):
                runs_root = review.parent.parent
                if runs_root.is_dir():
                    with self._retention_lock:
                        prune_finished_runs(db_path=self.queue.path, runs_root=runs_root,
                                            keep_finished=MIN_KEEP_FINISHED, dry_run=False)
        except Exception:  # noqa: BLE001, S110
            # Retention is housekeeping; the terminal queue record is already committed.
            pass
        return completed

    def _run_once(self) -> SandboxJob | None:
        # Expired rows become visible even when the supervisor is idle.
        self.queue.recover_interrupted_jobs()
        job = self._claim()
        return self._execute(job) if job is not None else None

    def run_once(self) -> SandboxJob | None:
        _reject_elevated_host()
        with _supervisor_lock(self.lock_file):
            return self._run_once()

    def serve_forever(self, stop_event: threading.Event | None = None, *, exit_on_cleanup_hold: bool = False) -> None:
        _reject_elevated_host()
        stop = stop_event or threading.Event()
        generation = _SupervisorGeneration(_PROJECT_ROOT)
        with _supervisor_lock(self.lock_file):
            reload_requested = self._serve_workers(stop, generation, exit_on_cleanup_hold=exit_on_cleanup_hold)
        # Check AFTER unlocking: a producer whose candidate lost the lock before
        # we released it has already committed its job to the queue.
        if reload_requested and not stop.is_set() and self.queue.list_jobs(status="queued", limit=1):
            spawn_supervisor(
                self.queue.path.resolve(), max_concurrent=self.max_concurrent,
                max_total_memory_mb=self.max_total_memory_mb, max_total_cpus=self.max_total_cpus,
                exit_on_cleanup_hold=exit_on_cleanup_hold,
            )

    def _serve_workers(self, stop: threading.Event, generation: _SupervisorGeneration, *,
                       exit_on_cleanup_hold: bool) -> bool:
        futures: set[Future[SandboxJob]] = set()
        reload_requested = False
        # The pool drains without cancelling workers or releasing the supervisor lock.
        with ThreadPoolExecutor(max_workers=self.max_concurrent, thread_name_prefix="sandbox-job") as pool:
            while not stop.is_set():
                for future in tuple(futures):
                    if future.done():
                        future.result()  # Surface queue/lease errors rather than silently dropping a worker.
                        futures.remove(future)
                if reload_requested := generation.changed():
                    break
                self.queue.recover_interrupted_jobs()
                if exit_on_cleanup_hold and self.queue.cleanup_hold_job_id() is not None:
                    break
                while len(futures) < self.max_concurrent and not stop.is_set():
                    if reload_requested := generation.changed():
                        break
                    job = self._claim()
                    if job is None:
                        break
                    futures.add(pool.submit(self._execute, job))
                if reload_requested:
                    break
                stop.wait(self.poll_interval)
        for future in futures:
            future.result()
        return reload_requested

    def reconcile(self, job_id: str) -> SandboxJob:
        """Explicit operator action, only for one interrupted/uncertain queue job."""
        _reject_elevated_host()
        with _supervisor_lock(self.lock_file):
            self.queue.recover_interrupted_jobs()
            job = self.queue.get(job_id)
            if job is None or job.status not in ("failed", "cancelled") or job.cleanup_status not in (
                "unknown", "cleanup_failed",
            ):
                raise SandboxQueueError("no uncertain cleanup for this job")
            self.broker.reconcile(_broker_job_id(job))
            return self.queue.record_verified_cleanup(job_id)


def _status(job: SandboxJob) -> dict[str, Any]:
    # Public status doesn't serialize the persisted task text or preview inputs.
    return {"job_id": job.job_id, "status": job.status, "cleanup_status": job.cleanup_status,
            "depends_on_job_id": job.request.depends_on_job_id, "provider": job.request.provider,
            "model": job.request.model, "steps": job.steps, "tool_calls": job.tool_calls,
            "compactions": job.compactions, "max_steps": job.request.limits.max_steps,
            "max_tool_calls": job.request.limits.max_tool_calls, "deadline_seconds": job.request.limits.deadline_seconds,
            "created_at": job.created_at, "started_at": job.started_at,
            "finished_at": job.finished_at, "cancellation_requested": job.cancellation_requested,
            "last_heartbeat_at": job.last_heartbeat_at, "session_status": job.session_status, "error_code": job.error_code,
            "review_dir": str(job.request.review_dir), "sandbox_id": job.sandbox_id, "vm_id": job.vm_id,
            "resume_count": job.resume_count, "estimated_cost_usd": job.estimated_cost_usd, "epoch": job.epoch}


def _enqueue(queue: SandboxQueue, args: argparse.Namespace) -> SandboxJob:
    with args.profile.open("rb") as stream:
        raw = stream.read(256 * 1024 + 1)
    profile = parse_profile(raw)
    if requires_snapshot(profile):
        raise ValueError("working_tree jobs must be approved through F9 to freeze the preview")
    work, review = args.work_root.resolve(), args.review_dir.resolve()
    _check_output_paths(_source_paths(profile), work, review)
    if review.exists():
        raise ValueError("review directory already exists")
    preview = _verified_preview(profile, args.approve_preview)
    summary = {key: preview[key] for key in ("total_files", "total_bytes", "preview_sha256")}
    return queue.enqueue(ApprovedSandboxJob(
        profile_json=canonical(json.loads(raw)).decode("ascii"), preview_sha256=args.approve_preview,
        provider=args.provider, model=args.model, task_prompt=_task(args, is_fixture=False),
        work_root=work, review_dir=review, preview_summary_json=canonical(summary).decode("ascii"),
        depends_on_job_id=args.depends_on, limits=SandboxLimits(
            max_steps=args.max_steps, max_tool_calls=args.max_tool_calls, deadline_seconds=args.deadline_seconds,
            memory_mb=args.memory_mb, cpus=args.cpus, keep_recent_steps=args.keep_recent_steps,
            compact_every_steps=args.compact_every_steps, max_cost_usd=args.max_cost_usd,
            max_stalled_epochs=args.max_stalled_epochs, allow_overlap=args.allow_overlap,
            verify_command=args.verify_command, verify_source=args.verify_source,
        ).with_default_run_budget(),
    ))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, default=default_queue_db_path())
    commands = parser.add_subparsers(dest="command", required=True)
    enqueue = commands.add_parser("enqueue", help="queue an already-reviewed preview; no VM or API call")
    for option in ("profile", "work-root", "review-dir", "task-file"):
        enqueue.add_argument(f"--{option}", required=True, type=Path)
    enqueue.set_defaults(task=None)
    for option in ("approve-preview", "provider", "model"):
        enqueue.add_argument(f"--{option}", required=True)
    enqueue.add_argument("--depends-on")
    defaults = SandboxLimits()
    enqueue.add_argument("--max-steps", type=int, default=defaults.max_steps)
    enqueue.add_argument("--max-tool-calls", type=int, default=defaults.max_tool_calls)
    enqueue.add_argument("--deadline-seconds", type=float, default=defaults.deadline_seconds)
    enqueue.add_argument("--keep-recent-steps", type=int, default=defaults.keep_recent_steps)
    enqueue.add_argument("--compact-every-steps", type=int, default=defaults.compact_every_steps)
    enqueue.add_argument("--max-cost-usd", type=float, default=defaults.max_cost_usd)
    enqueue.add_argument("--max-stalled-epochs", type=int, default=defaults.max_stalled_epochs)
    enqueue.add_argument("--verify-command", default=defaults.verify_command, help="fixed verification command inside the guest")
    enqueue.add_argument("--verify-source", default=defaults.verify_source, help="writable source for guest verification")
    enqueue.add_argument("--allow-overlap", action=argparse.BooleanOptionalAction, default=defaults.allow_overlap)
    enqueue.add_argument("--cpus", type=int, default=defaults.cpus)
    enqueue.add_argument("--memory-mb", type=int, default=defaults.memory_mb)
    serve = commands.add_parser("serve", help="run a supervisor independent of chat")
    serve.add_argument("--exit-on-cleanup-hold", action="store_true", help="leave the lock free for operator reconciliation")
    serve.add_argument("--max-concurrent", type=int, default=1, help="maximum simultaneous jobs (opt-in parallelism)")
    serve.add_argument("--max-total-memory-mb", type=int, default=16384)
    serve.add_argument("--max-total-cpus", type=int, default=8)
    commands.add_parser("run-once")
    commands.add_parser("status").add_argument("--job-id")
    commands.add_parser("cancel").add_argument("--job-id", required=True)
    reconcile = commands.add_parser("reconcile", help="explicitly clean up one exact, uncertain job")
    reconcile.add_argument("--job-id", required=True)
    reconcile.add_argument("--broker-only", action="store_true", help="one-off Gate C broker job outside this queue")
    args = parser.parse_args(argv)
    try:
        _reject_elevated_host()
        if args.command == "reconcile" and args.broker_only:
            print(json.dumps(SandboxBrokerClient().reconcile(args.job_id)))
            return 0
        queue = SandboxQueue(args.db_path.resolve())
        if args.command == "enqueue":
            result: Any = _status(_enqueue(queue, args))
        elif args.command == "status":
            if args.job_id is None:
                result = [_status(job) for job in queue.list_jobs()]
            else:
                job = queue.get(args.job_id)
                if job is None:
                    raise SandboxQueueError("unknown sandbox job")
                result = _status(job)
        elif args.command == "cancel":
            result = _status(queue.request_cancel(args.job_id))
        else:
            broker = SandboxBrokerClient()
            if not broker.is_installed():
                raise SandboxQueueError("sandbox broker not installed; no job was started")
            if args.command == "serve":
                runner = SandboxRunner(queue, broker=broker, max_concurrent=args.max_concurrent,
                                       max_total_memory_mb=args.max_total_memory_mb, max_total_cpus=args.max_total_cpus)
                runner.serve_forever(exit_on_cleanup_hold=args.exit_on_cleanup_hold)
                return 0
            runner = SandboxRunner(queue, broker=broker)
            if args.command == "reconcile":
                result = _status(runner.reconcile(args.job_id))
            else:
                job = runner.run_once()
                result = _status(job) if job is not None else None
        print(json.dumps(result, indent=2))
        return 0
    except KeyboardInterrupt:
        return 130
    except (SandboxQueueError, BrokerOutcomeUnknown, BrokerRejected) as exc:
        print(f"Sandbox supervisor: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - report only safe diagnostics at the CLI boundary
        print(f"Sandbox supervisor failed ({type(exc).__name__}).", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
