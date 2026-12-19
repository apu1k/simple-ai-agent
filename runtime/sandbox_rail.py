"""Credential-free display metadata for the sandbox worker rail."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING, Any

from night_shifts.sandbox_queue import SandboxJob, SandboxQueue, SandboxQueueError

if TYPE_CHECKING:
    from editing.store import EditStore

_TERMINAL = frozenset({"completed", "failed", "cancelled"})
_HOLD = frozenset({"unknown", "cleanup_failed"})
_GROUP = {"paused": 0, "running": 1, "queued": 2, "proposed": 3}
_OTHER_GROUP = 4
_PAUSE_REASONS = {
    "paused_quota": "quota",
    "paused_stall": "stalled",
    "paused_budget": "budget",
    "paused_disk_low": "disk low",
    "paused_steps": "step limit",
    "paused_tools": "tool-call limit",
    "paused_deadline": "deadline",
}
_SESSION_STATUSES = frozenset(_PAUSE_REASONS) | frozenset({
    "completed", "max_steps_reached", "tool_limit_reached", "timed_out", "context_limit_reached", "cancelled",
    "policy_stopped", "budget_exceeded", "safety_halted",
})
_DISPLAY_LIMIT = 24
_SCAN_LIMIT = 32
_MAX_REVIEWED_BYTES = 64 * 1024
# Each fixed-format ID needs 39 bytes including its quotes and separator.
_MAX_REVIEWED_IDS = (_MAX_REVIEWED_BYTES - 1) // 39
_JOB_ID = re.compile(r"sbx-[0-9a-f]{32}")
_PROVIDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,199}")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DISMISS_LOCK = Lock()
_QUEUE_ERRORS = (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError)


class _RailQueue(SandboxQueue):
    def _connect(self) -> sqlite3.Connection:
        db = super()._connect()
        # This is optional telemetry, not a queue operation worth waiting for.
        db.execute("PRAGMA busy_timeout=25")
        return db


def _job_id(value: object) -> bool:
    return isinstance(value, str) and _JOB_ID.fullmatch(value) is not None


def _sidecar(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".reviewed.json")


def _load_reviewed(path: Path) -> list[str]:
    try:
        if not path.is_file():
            return []
        with path.open("rb") as stream:
            payload = stream.read(_MAX_REVIEWED_BYTES + 1)
        if len(payload) <= _MAX_REVIEWED_BYTES:
            items = json.loads(payload)
            if isinstance(items, list) and all(_job_id(item) for item in items):
                return list(dict.fromkeys(items))
    except (OSError, ValueError, RecursionError):
        pass
    return []


def _save_reviewed(path: Path, ids: list[str]) -> None:
    retained = ids[-_MAX_REVIEWED_IDS:]
    temp_path: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=path.name + ".", delete=False) as stream:
            temp_path = Path(stream.name)
            json.dump(retained, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _nonnegative_int(value: object) -> int:
    return max(0, value) if type(value) is int else 0


def _cost(value: Any) -> float:
    try:
        amount = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return round(amount, 4) if math.isfinite(amount) and amount > 0 else 0.0


def paused_label(session_status: str | None) -> str:
    reason = _PAUSE_REASONS.get(session_status) if isinstance(session_status, str) else None
    return f"paused ({reason})" if reason else "paused"


def worker_cost_label(estimated: float, cap: float, *, separator: str = "/") -> str:
    if cap > 0:
        return f"${estimated:.2f}{separator}${cap:.2f}"
    return f"${estimated:.2f}" if estimated > 0 else ""


def _summary(job_id: str, state: str, provider: str, model: str, max_steps: int, *,
             steps: int = 0, tool_calls: int = 0, pending_id: int | None = None,
             error_code: str | None = None, cleanup_status: str | None = None,
             session_status: str | None = None, epoch: int = 0, estimated_cost_usd: float = 0.0,
             max_cost_usd: float = 0.0, resume_count: int = 0) -> dict[str, Any]:
    # Explicit allowlist: never serialize plans, queue requests, or review bundles.
    steps = steps if type(steps) is int else 0
    max_steps = max_steps if type(max_steps) is int else 0
    tool_calls = tool_calls if type(tool_calls) is int else 0
    provider = provider if _PROVIDER.fullmatch(provider) else ""
    model = model if _MODEL.fullmatch(model) else ""
    session_status = session_status if isinstance(session_status, str) and session_status in _SESSION_STATUSES else None
    epoch = _nonnegative_int(epoch)
    estimated_cost_usd = _cost(estimated_cost_usd)
    max_cost_usd = _cost(max_cost_usd)
    label = {
        "paused": paused_label(session_status),
        "proposed": f"proposed in F9 (#{pending_id})",
        "apply_pending": f"ready in F9 (apply #{pending_id})",
        "cleanup_hold": f"cleanup hold ({cleanup_status})",
    }.get(state, state)
    details = [f"{job_id} · {label} ({steps}/{max_steps})"]
    details.extend(filter(None, (model, f"epoch {epoch}" if epoch > 0 else "",
                                 worker_cost_label(estimated_cost_usd, max_cost_usd))))
    return {
        "key": f"pending:{pending_id}" if state == "proposed" else job_id,
        "job_id": job_id, "state": state, "provider": provider, "model": model,
        "steps": steps, "max_steps": max_steps, "tool_calls": tool_calls,
        "pending_id": pending_id, "error_code": error_code if error_code and _ERROR_CODE.fullmatch(error_code) else None,
        "cleanup_status": cleanup_status,
        "session_status": session_status, "epoch": epoch, "resume_count": _nonnegative_int(resume_count),
        "estimated_cost_usd": estimated_cost_usd, "max_cost_usd": max_cost_usd,
        "tooltip": " · ".join(details),
    }


def _edit_metadata(edit_store: EditStore | None) -> tuple[list[dict[str, Any]], set[str], dict[str, int]]:
    proposed: list[dict[str, Any]] = []
    reviewed: set[str] = set()
    pending: dict[str, int] = {}
    if edit_store is not None:
        for edit in edit_store.all().values():
            job = edit.sandbox_job
            apply = edit.sandbox_apply
            if edit.kind == "sandbox_job" and edit.status == "pending" and job and _job_id(job.job_id):
                proposed.append(_summary(job.job_id, "proposed", job.provider, job.model, job.max_steps,
                                         pending_id=edit.id, max_cost_usd=getattr(job, "max_cost_usd", 0.0)))
            elif edit.kind == "sandbox_apply" and apply and _job_id(apply.job_id):
                if edit.status in ("applied", "rejected"):
                    reviewed.add(apply.job_id)
                elif edit.status == "pending":
                    pending[apply.job_id] = edit.id
    return proposed, reviewed, pending


def _read_jobs(queue: SandboxQueue, limit: int) -> list[SandboxJob]:
    jobs = queue.list_jobs(limit=limit)
    if len(jobs) == limit:
        # Newer jobs must not push paused workers or an unreconciled cleanup hold off the rail.
        seen = {job.job_id for job in jobs}
        jobs.extend(job for job in queue.list_jobs(status="paused", limit=_DISPLAY_LIMIT) if job.job_id not in seen)
        if not any(job.cleanup_status in _HOLD for job in jobs):
            hold_id = queue.cleanup_hold_job_id()
            hold = queue.get(hold_id) if hold_id else None
            if hold is not None and hold.cleanup_status in _HOLD:
                jobs.append(hold)
    return jobs


def _default_queue_db_path() -> Path:
    from night_shifts.sandbox_runner import default_queue_db_path

    return default_queue_db_path()


def list_sandbox_workers(edit_store: EditStore | None, *, db_path: Path | None = None,
                         limit: int = _SCAN_LIMIT) -> list[dict[str, Any]]:
    """Combine F9 proposals with recent queue status, without exposing job content."""
    proposed, reviewed, pending = _edit_metadata(edit_store)
    workers = [(worker, worker["pending_id"]) for worker in proposed]
    try:
        path = (db_path or _default_queue_db_path()).resolve()
        if path.is_file():
            jobs = _read_jobs(_RailQueue(path, read_only=True), limit)
            reviewed.update(_load_reviewed(_sidecar(path)))
            for job in jobs:
                if not _job_id(job.job_id):
                    continue
                pending_id = None
                if job.cleanup_status in _HOLD:
                    state = "cleanup_hold"
                elif job.status == "paused":
                    state = "paused"
                elif job.status in ("provisioning", "running"):
                    state = "running"
                elif job.status == "queued":
                    state = "queued"
                elif job.status in _TERMINAL:
                    pending_id = pending.get(job.job_id)
                    if pending_id is not None:
                        state = "apply_pending"
                    elif job.job_id in reviewed:
                        continue
                    else:
                        state = job.status
                else:
                    continue
                workers.append((_summary(
                    job.job_id, state, job.request.provider, job.request.model, job.request.limits.max_steps,
                    steps=job.steps, tool_calls=job.tool_calls, pending_id=pending_id,
                    error_code=job.error_code, cleanup_status=job.cleanup_status,
                    session_status=getattr(job, "session_status", None),
                    epoch=getattr(job, "epoch", 0) or job.compactions,
                    estimated_cost_usd=getattr(job, "estimated_cost_usd", 0.0),
                    max_cost_usd=getattr(job.request.limits, "max_cost_usd", 0.0),
                    resume_count=getattr(job, "resume_count", 0),
                ), job.created_at))
    except _QUEUE_ERRORS:
        # Missing/unreadable queue or malformed SQLite data should not hide F9 proposals.
        workers = [(worker, worker["pending_id"]) for worker in proposed]
    # Newest creation first within each group; heartbeats only change dot details.
    workers.sort(key=lambda item: (_GROUP.get(item[0]["state"], _OTHER_GROUP), -item[1], item[0]["job_id"]))
    visible = workers[:_DISPLAY_LIMIT]
    holds = [item for item in workers[_DISPLAY_LIMIT:] if item[0]["state"] == "cleanup_hold"]
    if holds:
        visible = visible[:max(0, _DISPLAY_LIMIT - len(holds))] + holds[:_DISPLAY_LIMIT]
    return [worker for worker, _ in visible]


def dismiss_sandbox_jobs(job_ids: list[str] | None = None, *, edit_store: EditStore | None = None,
                         db_path: Path | None = None) -> list[str]:
    """Persist dismissals for finished, cleaned jobs with no pending F9 apply."""
    with _DISMISS_LOCK:
        try:
            path = (db_path or _default_queue_db_path()).resolve()
            if not path.is_file():
                return []
            if job_ids is None:
                job_ids = [worker["job_id"] for worker in list_sandbox_workers(edit_store, db_path=path)
                           if worker["state"] in _TERMINAL]
            _, reviewed, pending = _edit_metadata(edit_store)
            queue = _RailQueue(path, read_only=True)
            sidecar = _sidecar(path)
            existing = _load_reviewed(sidecar)
            reviewed.update(existing)
            dismissed = []
            for job_id in dict.fromkeys(job_ids):
                if not _job_id(job_id) or job_id in reviewed or job_id in pending:
                    continue
                job = queue.get(job_id)
                if job is not None and job.status in _TERMINAL and job.cleanup_status == "cleaned":
                    dismissed.append(job_id)
            if dismissed:
                _save_reviewed(sidecar, existing + dismissed)
            return dismissed[-_MAX_REVIEWED_IDS:]
        except _QUEUE_ERRORS:
            return []


def _control_queue(job_id: str, db_path: Path | None) -> SandboxQueue:
    if not _job_id(job_id):
        raise ValueError("Invalid sandbox job ID")
    path = (db_path or _default_queue_db_path()).resolve()
    if not path.is_file():
        raise SandboxQueueError("Sandbox queue does not exist")
    return SandboxQueue(path)


def steer_sandbox_job(job_id: str, message: str, *, db_path: Path | None = None) -> dict[str, Any]:
    """Queue a live note without returning its contents."""
    if not isinstance(message, str) or not message.strip() or len(message) > 4000:
        raise ValueError("Steering message must be nonempty and at most 4000 characters")
    from editing.sandbox_job import submit_sandbox_steering

    return submit_sandbox_steering(_control_queue(job_id, db_path), job_id, message)


def resume_sandbox_job(job_id: str, *, extra_steps: int = 0, extra_deadline_seconds: float = 0.0,
                       max_cost_usd: float | None = None, extra_tool_calls: int = 0, db_path: Path | None = None) -> dict[str, Any]:
    """Requeue a paused job through the queue's cleanup and limit checks."""
    from editing.sandbox_job import resume_approved_sandbox_job

    job, _ = resume_approved_sandbox_job(
        _control_queue(job_id, db_path), job_id, extra_steps=extra_steps, extra_deadline_seconds=extra_deadline_seconds, max_cost_usd=max_cost_usd, extra_tool_calls=extra_tool_calls,
    )
    limits = job.request.limits
    return {
        "job_id": job.job_id, "status": job.status, "resume_count": _nonnegative_int(getattr(job, "resume_count", 0)),
        "max_steps": limits.max_steps, "max_tool_calls": limits.max_tool_calls, "deadline_seconds": limits.deadline_seconds, "max_cost_usd": limits.max_cost_usd,
    }
