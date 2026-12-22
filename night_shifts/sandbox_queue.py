"""Unelevated durable queue for explicitly approved, disposable sandbox jobs.

The queue never calls a provider or Hyper-V. A runner must hold the supervisor
process lock before recovering expired leases, and independently verify cleanup
before clearing an unknown outcome. A lease expiring is not proof a VM stopped.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from editing.model import validate_sandbox_verification, validate_worker_model_settings
from night_shifts.gate_b_profile import PreviewError, parse_profile, requires_snapshot
from night_shifts.sandbox_policy import (
    SandboxPolicy,
    policies_may_overlap,
    validate_sandbox_policy,
)

JobStatus = Literal["queued", "provisioning", "running", "paused", "completed", "failed", "cancelled"]
CleanupStatus = Literal["pending", "cleaned", "cleanup_failed", "unknown"]
TerminalStatus = Literal["completed", "failed", "cancelled"]
TerminalCleanup = Literal["cleaned", "cleanup_failed", "unknown"]
_SHA = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[0-9a-f]{32}")
_JOB_ID = re.compile(r"sbx-[0-9a-f]{32}")
_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_RUNNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_PROVIDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,199}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
LIMIT_PAUSE_REASONS = {
    "max_steps_reached": "paused_steps",
    "tool_limit_reached": "paused_tools",
    "timed_out": "paused_deadline",
}
PAUSE_SESSION_STATUSES = frozenset({"paused_quota", "paused_stall", "paused_budget", "paused_disk_low",
                                    *LIMIT_PAUSE_REASONS.values()})
_SESSION_STATUSES = PAUSE_SESSION_STATUSES | frozenset({
    "completed", "max_steps_reached", "tool_limit_reached", "timed_out", "context_limit_reached", "cancelled",
    "policy_stopped", "budget_exceeded", "safety_halted",
})
_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS sandbox_jobs (
    job_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    status TEXT NOT NULL CHECK(status IN ('queued','provisioning','running','paused','completed','failed','cancelled')),
    cleanup_status TEXT NOT NULL CHECK(cleanup_status IN ('pending','cleaned','cleanup_failed','unknown')),
    depends_on_job_id TEXT REFERENCES sandbox_jobs(job_id),
    profile_json TEXT NOT NULL,
    preview_sha256 TEXT NOT NULL,
    preview_summary_json TEXT NOT NULL,
    snapshot_manifest_sha256 TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    model_settings_json TEXT NOT NULL DEFAULT '{}',
    policy_json TEXT NOT NULL DEFAULT '{}',
    task_prompt TEXT NOT NULL,
    limits_json TEXT NOT NULL,
    work_root TEXT NOT NULL,
    review_dir TEXT NOT NULL UNIQUE,
    cancellation_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancellation_requested IN (0,1)),
    runner_id TEXT,
    lease_expires_at REAL,
    sandbox_id TEXT,
    vm_id TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    compactions INTEGER NOT NULL DEFAULT 0,
    last_heartbeat_at REAL,
    session_status TEXT,
    error_code TEXT,
    allow_sensitive_names INTEGER NOT NULL DEFAULT 0 CHECK(allow_sensitive_names IN (0,1)),
    resume_count INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0 CHECK(estimated_cost_usd >= 0),
    epoch INTEGER NOT NULL DEFAULT 0 CHECK(epoch >= 0)
);
"""
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS sandbox_jobs_fifo ON sandbox_jobs(status, created_at)",
    "CREATE INDEX IF NOT EXISTS sandbox_jobs_deps ON sandbox_jobs(depends_on_job_id)",
)
_SCHEMA = _JOBS_SCHEMA + ";".join(_INDEXES) + ";" + """
CREATE TABLE IF NOT EXISTS sandbox_steering_notes (
    note_id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES sandbox_jobs(job_id),
    message TEXT NOT NULL,
    created_at REAL NOT NULL,
    delivered_at REAL
);
CREATE INDEX IF NOT EXISTS sandbox_steering_pending ON sandbox_steering_notes(job_id, note_id)
WHERE delivered_at IS NULL;
"""


class SandboxQueueError(RuntimeError):
    """A requested queue state transition was not permitted."""


def _bounded_int(value: int, minimum: int, maximum: int, name: str) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")


def _validate_capacity(max_concurrent: int, max_total_memory_mb: int, max_total_cpus: int) -> None:
    for name, value in (("max_concurrent", max_concurrent), ("max_total_memory_mb", max_total_memory_mb),
                        ("max_total_cpus", max_total_cpus)):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class SandboxLimits:
    max_steps: int = 96
    max_tool_calls: int = 200
    deadline_seconds: float = 900.0
    compact_trigger_bytes: int = 512 * 1024
    keep_recent_steps: int = 2
    memory_mb: int = 4096
    cpus: int = 2
    compact_every_steps: int = 16
    max_cost_usd: float = 0.0
    max_stalled_epochs: int = 3
    allow_overlap: bool = True
    verify_command: str = ""
    verify_source: str = ""

    def __post_init__(self) -> None:
        command, source = validate_sandbox_verification(self.verify_command, self.verify_source)
        object.__setattr__(self, "verify_command", command)
        object.__setattr__(self, "verify_source", source)
        for name, value, low, high in (
            ("max_steps", self.max_steps, 1, 2400), ("max_tool_calls", self.max_tool_calls, 1, 10000),
            ("keep_recent_steps", self.keep_recent_steps, 0, 20), ("memory_mb", self.memory_mb, 1024, 16384),
            ("cpus", self.cpus, 1, 8), ("compact_every_steps", self.compact_every_steps, 0, 100),
            ("max_stalled_epochs", self.max_stalled_epochs, 0, 50),
        ):
            _bounded_int(value, low, high, name)
        if type(self.deadline_seconds) not in (int, float) or not 0 < self.deadline_seconds <= 86400:
            raise ValueError("deadline_seconds must be positive and at most 86400")
        if type(self.max_cost_usd) not in (int, float) or not 0 <= self.max_cost_usd <= 1000:
            raise ValueError("max_cost_usd must be from 0 to 1000")
        if type(self.allow_overlap) is not bool:
            raise ValueError("allow_overlap must be a boolean")
        trigger = self.compact_trigger_bytes
        if type(trigger) is not int or (trigger != 0 and not 32 * 1024 <= trigger < 2 * 1024 * 1024):
            raise ValueError("compact_trigger_bytes must be zero or at least 32 KiB and below 2 MiB")

    def with_default_run_budget(self) -> SandboxLimits:
        """Choose a cost cap for a new proposal without changing old persisted limits."""
        return replace(self, max_cost_usd=10.0) if self.deadline_seconds > 3600 and self.max_cost_usd == 0 else self


@dataclass(frozen=True)
class ApprovedSandboxJob:
    """Immutable input captured at approval; the runner revalidates the snapshot.

    Do not place credentials in the task prompt. The final model text and any
    tool payloads belong only in the review bundle, never in queue telemetry.
    """

    profile_json: str
    preview_sha256: str
    provider: str
    model: str
    task_prompt: str = field(repr=False)
    work_root: Path
    review_dir: Path
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    preview_summary_json: str = field(default="{}", repr=False)
    depends_on_job_id: str | None = None
    allow_sensitive_names: bool = False
    model_settings: dict[str, Any] = field(default_factory=dict)
    policy: SandboxPolicy = field(default_factory=SandboxPolicy)
    snapshot_manifest_sha256: str | None = None

    @property
    def snapshot_dir(self) -> Path | None:
        # Keep it alongside work/review so retention treats all artifacts as
        # one run. No independently supplied path is trusted from the queue.
        return self.review_dir.parent / "snapshot" if self.snapshot_manifest_sha256 is not None else None


@dataclass(frozen=True)
class SandboxJob:
    job_id: str
    request: ApprovedSandboxJob = field(repr=False)
    status: JobStatus
    cleanup_status: CleanupStatus
    created_at: float
    updated_at: float
    started_at: float | None
    finished_at: float | None
    cancellation_requested: bool
    runner_id: str | None
    lease_expires_at: float | None
    sandbox_id: str | None
    vm_id: str | None
    steps: int
    tool_calls: int
    compactions: int
    last_heartbeat_at: float | None
    session_status: str | None
    error_code: str | None
    resume_count: int = 0
    estimated_cost_usd: float = 0.0
    epoch: int = 0

    @property
    def safety_halted(self) -> bool:
        return self.session_status == "safety_halted" or self.error_code == "safety_watcher_halted"

    @property
    def safety_quarantined(self) -> bool:
        return self.safety_halted or os.path.lexists(self.request.review_dir / "quarantine")


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json_object(text: str, limit: int) -> str:
    if not isinstance(text, str) or len(text.encode("utf-8")) > limit:
        raise ValueError("invalid or oversized JSON snapshot")
    try:
        value = json.loads(text, object_pairs_hook=_unique)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")  # noqa: TRY004 - invalid serialized input
        canonical = _json(value)
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON snapshot") from None
    if len(canonical) > limit:
        raise ValueError("canonical JSON snapshot exceeds its limit")
    return canonical


def _job(row: sqlite3.Row) -> SandboxJob:
    columns = row.keys()  # sqlite3.Row membership tests values, not column names.
    settings = json.loads(row["model_settings_json"], object_pairs_hook=_unique) if "model_settings_json" in columns else {}
    policy = json.loads(row["policy_json"], object_pairs_hook=_unique) if "policy_json" in columns else {}
    return SandboxJob(
        job_id=row["job_id"], request=ApprovedSandboxJob(
            profile_json=row["profile_json"], preview_sha256=row["preview_sha256"], provider=row["provider"],
            model=row["model"], task_prompt=row["task_prompt"], work_root=Path(row["work_root"]),
            review_dir=Path(row["review_dir"]), limits=SandboxLimits(**json.loads(row["limits_json"])),
            preview_summary_json=row["preview_summary_json"], depends_on_job_id=row["depends_on_job_id"],
            allow_sensitive_names=("allow_sensitive_names" in columns and bool(row["allow_sensitive_names"])),
            model_settings=validate_worker_model_settings(settings), policy=validate_sandbox_policy(policy),
            snapshot_manifest_sha256=row["snapshot_manifest_sha256"] if "snapshot_manifest_sha256" in columns else None,
        ), status=row["status"], cleanup_status=row["cleanup_status"], created_at=row["created_at"],
        updated_at=row["updated_at"], started_at=row["started_at"], finished_at=row["finished_at"],
        cancellation_requested=bool(row["cancellation_requested"]), runner_id=row["runner_id"],
        lease_expires_at=row["lease_expires_at"], sandbox_id=row["sandbox_id"], vm_id=row["vm_id"],
        steps=row["steps"], tool_calls=row["tool_calls"], compactions=row["compactions"],
        last_heartbeat_at=row["last_heartbeat_at"], session_status=row["session_status"], error_code=row["error_code"],
        resume_count=row["resume_count"] if "resume_count" in columns else 0,
        estimated_cost_usd=row["estimated_cost_usd"] if "estimated_cost_usd" in columns else 0.0,
        epoch=row["epoch"] if "epoch" in columns else 0,
    )


class SandboxQueue:
    """Resource- and scope-aware admissions serialized by immediate transactions."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path.resolve()
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
        # A legacy CHECK constraint cannot be widened with ALTER COLUMN. Rebuild
        # under one write lock, preserving rowids (FIFO tie-breaking) and foreign keys.
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("BEGIN IMMEDIATE")
            columns = {row['name'] for row in db.execute('PRAGMA table_info(sandbox_jobs)')}
            if 'allow_sensitive_names' not in columns:
                db.execute('ALTER TABLE sandbox_jobs ADD COLUMN allow_sensitive_names '
                           'INTEGER NOT NULL DEFAULT 0 CHECK(allow_sensitive_names IN (0,1))')
            if 'model_settings_json' not in columns:
                db.execute("ALTER TABLE sandbox_jobs ADD COLUMN model_settings_json TEXT NOT NULL DEFAULT '{}'")
            if 'policy_json' not in columns:
                db.execute("ALTER TABLE sandbox_jobs ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}'")
            if 'resume_count' not in columns:
                db.execute("ALTER TABLE sandbox_jobs ADD COLUMN resume_count INTEGER NOT NULL DEFAULT 0")
            if 'estimated_cost_usd' not in columns:
                db.execute('ALTER TABLE sandbox_jobs ADD COLUMN estimated_cost_usd '
                           'REAL NOT NULL DEFAULT 0.0 CHECK(estimated_cost_usd >= 0)')
            if 'snapshot_manifest_sha256' not in columns:
                db.execute('ALTER TABLE sandbox_jobs ADD COLUMN snapshot_manifest_sha256 TEXT')
            if 'epoch' not in columns:
                db.execute('ALTER TABLE sandbox_jobs ADD COLUMN epoch INTEGER NOT NULL DEFAULT 0 CHECK(epoch >= 0)')
            schema = db.execute("SELECT sql FROM sqlite_master WHERE name='sandbox_jobs'").fetchone()[0]
            if "'paused'" not in schema:
                db.execute(_JOBS_SCHEMA.replace("IF NOT EXISTS sandbox_jobs (", "sandbox_jobs_new (", 1))
                names = ",".join(row["name"] for row in db.execute("PRAGMA table_info(sandbox_jobs_new)"))
                db.execute(f"INSERT INTO sandbox_jobs_new (rowid,{names}) SELECT rowid,{names} FROM sandbox_jobs")
                db.execute("DROP TABLE sandbox_jobs")
                db.execute("ALTER TABLE sandbox_jobs_new RENAME TO sandbox_jobs")
                for index in _INDEXES:
                    db.execute(index)
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise SandboxQueueError("could not migrate sandbox job references")

    def _connect(self) -> sqlite3.Connection:
        location = self.path.as_uri() + '?mode=ro' if self.read_only else str(self.path)
        db = sqlite3.connect(location, uri=self.read_only, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        if not self.read_only:
            db.execute("PRAGMA synchronous=NORMAL")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _get(db: sqlite3.Connection, job_id: str) -> SandboxJob | None:
        row = db.execute("SELECT * FROM sandbox_jobs WHERE job_id=?", (job_id,)).fetchone()
        return _job(row) if row is not None else None

    @classmethod
    def _required(cls, db: sqlite3.Connection, job_id: str) -> SandboxJob:
        job = cls._get(db, job_id)
        if job is None:
            raise SandboxQueueError("unknown sandbox job")
        return job

    @staticmethod
    def _changed(cursor: sqlite3.Cursor) -> None:
        if cursor.rowcount != 1:
            raise SandboxQueueError("sandbox job state or lease no longer permits this operation")

    def enqueue(self, request: ApprovedSandboxJob, *, job_id: str | None = None) -> SandboxJob:
        """Store one already approved request. Dependencies are immutable and preexist, so cannot cycle."""
        if not _SHA.fullmatch(request.preview_sha256):
            raise ValueError("expected the exact approved preview SHA-256")
        if not _PROVIDER.fullmatch(request.provider) or not _MODEL.fullmatch(request.model):
            raise ValueError("an explicit provider and model are required")
        if not request.task_prompt.strip() or len(request.task_prompt.encode("utf-8")) > 32 * 1024:
            raise ValueError("task prompt must be nonempty UTF-8 and at most 32 KiB")
        for path in (request.work_root, request.review_dir):
            if not path.is_absolute() or ".." in path.parts or len(path.parts) < 2:
                raise ValueError("work and review paths must be absolute non-root directories")
        profile = _json_object(request.profile_json, 256 * 1024)
        summary = _json_object(request.preview_summary_json, 64 * 1024)
        model_settings = _json(validate_worker_model_settings(request.model_settings))
        policy = _json(asdict(validate_sandbox_policy(request.policy)))
        if type(request.allow_sensitive_names) is not bool:
            raise ValueError("allow_sensitive_names must be a boolean")
        job_id = f"sbx-{uuid.uuid4().hex}" if job_id is None else job_id
        if not _JOB_ID.fullmatch(job_id):
            raise ValueError("invalid sandbox job ID")
        # Only enforce the new invariant on frozen jobs; retain the queue's
        # existing handling of legacy profile JSON.
        sources = json.loads(profile).get("sources")
        working_tree = isinstance(sources, list) and any(
            isinstance(source, dict) and source.get("input_mode") == "working_tree" for source in sources
        )
        manifest_sha = request.snapshot_manifest_sha256
        if working_tree or manifest_sha is not None:
            root = request.review_dir.parent
            if (not isinstance(manifest_sha, str) or not _SHA.fullmatch(manifest_sha) or root.name != job_id
                    or request.review_dir != root / "review" or request.work_root != root / "work"
                    or not requires_snapshot(parse_profile(profile.encode("ascii")))):
                raise ValueError("working_tree requires approved frozen snapshot metadata and standard run layout")
        with self._write() as db:
            now = time.time()
            dependency = request.depends_on_job_id
            if dependency is not None and self._required(db, dependency).status in ("failed", "cancelled"):
                raise SandboxQueueError("dependency did not complete")
            db.execute(
                """INSERT INTO sandbox_jobs (job_id, created_at, updated_at, status, cleanup_status,
                   depends_on_job_id, profile_json, preview_sha256, preview_summary_json, provider, model,
                   task_prompt, limits_json, work_root, review_dir, allow_sensitive_names, model_settings_json,
                   policy_json, snapshot_manifest_sha256)
                   VALUES (?, ?, ?, 'queued', 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, now, now, dependency, profile, request.preview_sha256, summary, request.provider,
                 request.model, request.task_prompt, _json(asdict(request.limits)), str(request.work_root),
                 str(request.review_dir), int(request.allow_sensitive_names), model_settings, policy, request.snapshot_manifest_sha256),
            )
            return self._required(db, job_id)

    def get(self, job_id: str) -> SandboxJob | None:
        with closing(self._connect()) as db:
            return self._get(db, job_id)

    def list_jobs(self, *, status: JobStatus | None = None, limit: int = 50) -> list[SandboxJob]:
        _bounded_int(limit, 1, 500, "limit")
        where = "WHERE status=?" if status is not None else ""
        params = (status, limit) if status is not None else (limit,)
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT * FROM sandbox_jobs {where} ORDER BY created_at DESC, rowid DESC LIMIT ?", params)
            return [_job(row) for row in rows]

    def cleanup_hold_job_id(self) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT job_id FROM sandbox_jobs WHERE cleanup_status IN ('cleanup_failed','unknown') "
                             "ORDER BY created_at, rowid LIMIT 1").fetchone()
        return row['job_id'] if row is not None else None

    @staticmethod
    def _resolve_dependencies(db: sqlite3.Connection, now: float) -> list[str]:
        # The recursive UNION walks every queued descendant in one atomic transition.
        rows = db.execute(
            """WITH RECURSIVE blocked(job_id) AS (
                   SELECT job_id FROM sandbox_jobs WHERE status IN ('failed','cancelled')
                   UNION
                   SELECT j.job_id FROM sandbox_jobs AS j JOIN blocked AS b
                   ON j.depends_on_job_id=b.job_id WHERE j.status='queued'
               )
               UPDATE sandbox_jobs SET status='cancelled', cleanup_status='cleaned', cancellation_requested=1,
                   error_code='dependency_not_completed', updated_at=?, finished_at=?
               WHERE status='queued' AND job_id IN (SELECT job_id FROM blocked) RETURNING job_id""",
            (now, now),
        )
        return sorted(row["job_id"] for row in rows)

    def resolve_blocked_dependencies(self) -> list[str]:
        with self._write() as db:
            return self._resolve_dependencies(db, time.time())

    def claim_next_job(
        self, runner_id: str, *, lease_seconds: int = 120, max_concurrent: int = 1,
        max_total_memory_mb: int = 16384, max_total_cpus: int = 8,
    ) -> SandboxJob | None:
        if not _RUNNER.fullmatch(runner_id):
            raise ValueError("invalid runner ID")
        _bounded_int(lease_seconds, 1, 3600, "lease_seconds")
        _validate_capacity(max_concurrent, max_total_memory_mb, max_total_cpus)
        with self._write() as db:
            if db.execute(
                "SELECT 1 FROM sandbox_jobs WHERE cleanup_status IN ('cleanup_failed','unknown') LIMIT 1",
            ).fetchone() is not None:
                return None
            now = time.time()
            self._resolve_dependencies(db, now)
            rows = db.execute("SELECT * FROM sandbox_jobs WHERE status IN ('provisioning','running')").fetchall()
            if len(rows) >= max_concurrent:
                return None
            # Expired leases still count until recovery/verified cleanup.
            active = [_job(row).request for row in rows]
            memory = max_total_memory_mb - sum(job.limits.memory_mb for job in active)
            cpus = max_total_cpus - sum(job.limits.cpus for job in active)
            eligible = db.execute(
                """SELECT j.* FROM sandbox_jobs AS j LEFT JOIN sandbox_jobs AS d
                   ON j.depends_on_job_id=d.job_id WHERE j.status='queued' AND j.cancellation_requested=0
                   AND (j.depends_on_job_id IS NULL OR (d.status='completed' AND d.cleanup_status='cleaned'))
                   ORDER BY j.created_at, j.rowid""",
            )
            for row in eligible:
                job = _job(row)
                request = job.request
                if request.limits.memory_mb > memory or request.limits.cpus > cpus:
                    continue
                strict_pairs = [other for other in active
                                if not (request.limits.allow_overlap and other.limits.allow_overlap)]
                if strict_pairs:
                    try:
                        sources = parse_profile(request.profile_json.encode('ascii')).sources
                        if any(policies_may_overlap(
                            request.policy, sources, other.policy, parse_profile(other.profile_json.encode('ascii')).sources,
                        ) for other in strict_pairs):
                            continue
                    except (PreviewError, ValueError):
                        continue  # Invalid snapshots cannot prove disjointness.
                db.execute(
                    """UPDATE sandbox_jobs SET status='provisioning', runner_id=?, started_at=?, updated_at=?,
                       last_heartbeat_at=?, lease_expires_at=? WHERE job_id=?""",
                    (runner_id, now, now, now, now + lease_seconds, job.job_id),
                )
                return self._required(db, job.job_id)
            return None

    def requeue_busy_job(self, job_id: str, runner_id: str) -> SandboxJob:
        """Retry only a leased start the broker explicitly rejected without creating a VM."""
        with self._write() as db:
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET
                   status=CASE cancellation_requested WHEN 1 THEN 'cancelled' ELSE 'queued' END,
                   cleanup_status=CASE cancellation_requested WHEN 1 THEN 'cleaned' ELSE 'pending' END,
                   finished_at=CASE cancellation_requested WHEN 1 THEN ? ELSE NULL END,
                   updated_at=?, started_at=NULL, runner_id=NULL, last_heartbeat_at=NULL, lease_expires_at=NULL,
                   error_code=NULL, session_status=NULL
                   WHERE job_id=? AND runner_id=? AND status='provisioning' AND cleanup_status='pending'
                   AND lease_expires_at>? AND sandbox_id IS NULL AND vm_id IS NULL""",
                (now, now, job_id, runner_id, now),
            ))
            self._resolve_dependencies(db, now)
            return self._required(db, job_id)

    def renew_lease(self, job_id: str, runner_id: str, *, lease_seconds: int = 120, steps: int | None = None,
                    tool_calls: int | None = None, compactions: int | None = None,
                    estimated_cost_usd: float | None = None, epoch: int | None = None) -> None:
        _bounded_int(lease_seconds, 1, 3600, "lease_seconds")
        for name, value, maximum in (("steps", steps, 2400), ("tool_calls", tool_calls, 10000),
                                     ("compactions", compactions, 10000), ("epoch", epoch, 2**63 - 1)):
            if value is not None:
                _bounded_int(value, 0, maximum, name)
        if estimated_cost_usd is not None:
            if type(estimated_cost_usd) not in (int, float) or not 0 <= estimated_cost_usd < float("inf"):
                raise ValueError("estimated_cost_usd must be a finite nonnegative number")
            estimated_cost_usd = float(estimated_cost_usd)
        with self._write() as db:
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET updated_at=?, last_heartbeat_at=?, lease_expires_at=?,
                   steps=MAX(steps,COALESCE(?,0)), tool_calls=MAX(tool_calls,COALESCE(?,0)),
                   compactions=MAX(compactions,COALESCE(?,0)),
                   estimated_cost_usd=MAX(estimated_cost_usd,COALESCE(?,0.0)), epoch=MAX(epoch,COALESCE(?,0))
                   WHERE job_id=? AND runner_id=? AND status IN ('provisioning','running') AND lease_expires_at>?""",
                (now, now, now + lease_seconds, steps, tool_calls, compactions, estimated_cost_usd, epoch,
                 job_id, runner_id, now),
            ))

    def mark_running(self, job_id: str, runner_id: str, *, sandbox_id: str, vm_id: str) -> SandboxJob:
        if not _ID.fullmatch(sandbox_id) or not _GUID.fullmatch(vm_id):
            raise ValueError("invalid sandbox or VM ID")
        with self._write() as db:
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET status='running', updated_at=?, sandbox_id=?, vm_id=?
                   WHERE job_id=? AND runner_id=? AND status='provisioning' AND lease_expires_at>?""",
                (now, sandbox_id, vm_id.lower(), job_id, runner_id, now),
            ))
            return self._required(db, job_id)

    def request_cancel(self, job_id: str) -> SandboxJob:
        with self._write() as db:
            now = time.time()
            db.execute(
                """UPDATE sandbox_jobs SET cancellation_requested=1, updated_at=?,
                   status=CASE WHEN status IN ('queued','paused') THEN 'cancelled' ELSE status END,
                   cleanup_status=CASE WHEN status IN ('queued','paused') THEN 'cleaned' ELSE cleanup_status END,
                   finished_at=CASE WHEN status IN ('queued','paused') THEN ? ELSE finished_at END
                   WHERE job_id=? AND status IN ('queued','paused','provisioning','running')""", (now, now, job_id),
            )
            self._resolve_dependencies(db, now)
            return self._required(db, job_id)

    def is_cancellation_requested(self, job_id: str, runner_id: str) -> bool:
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT cancellation_requested FROM sandbox_jobs WHERE job_id=? AND runner_id=?
                   AND status IN ('provisioning','running') AND lease_expires_at>?""", (job_id, runner_id, time.time()),
            ).fetchone()
            if row is None:
                raise SandboxQueueError("sandbox runner no longer owns the job lease")
            return bool(row["cancellation_requested"])

    def add_steering_note(self, job_id: str, message: str) -> dict[str, Any]:
        if not isinstance(message, str) or not message.strip() or len(message) > 4000:
            raise ValueError("steering message must be nonempty and at most 4000 characters")
        try:
            message.encode("utf-8")
        except UnicodeError:
            raise ValueError("steering message must be valid UTF-8") from None
        with self._write() as db:
            if self._required(db, job_id).status in ("completed", "failed", "cancelled"):
                raise SandboxQueueError("cannot steer a terminal sandbox job")
            now = time.time()
            note = db.execute("INSERT INTO sandbox_steering_notes(job_id,message,created_at) VALUES (?,?,?)",
                              (job_id, message, now))
            return {"job_id": job_id, "note_id": note.lastrowid, "created_at": now}

    def read_steering_notes(self, job_id: str, after_note_id: int = 0) -> list[tuple[int, str]]:
        """Read in order without acknowledging; the worker's checkpoint owns its cursor."""
        _bounded_int(after_note_id, 0, 2**63 - 1, "steering cursor")
        with closing(self._connect()) as db:
            self._required(db, job_id)
            return [(row["note_id"], row["message"]) for row in db.execute(
                "SELECT note_id, message FROM sandbox_steering_notes WHERE job_id=? AND note_id>? "
                "AND delivered_at IS NULL ORDER BY note_id", (job_id, after_note_id),
            )]

    def drain_steering_notes(self, job_id: str) -> list[str]:
        with self._write() as db:
            self._required(db, job_id)
            rows = db.execute(
                "UPDATE sandbox_steering_notes SET delivered_at=? WHERE job_id=? AND delivered_at IS NULL "
                "RETURNING note_id, message", (time.time(), job_id),
            ).fetchall()
            return [row["message"] for row in sorted(rows, key=lambda row: row["note_id"])]

    def record_safety_halt(self, job_id: str, runner_id: str) -> None:
        """Fence applying/resuming immediately, without releasing the VM's cleanup lease."""
        with self._write() as db:
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET session_status='safety_halted', error_code='safety_watcher_halted', updated_at=?
                   WHERE job_id=? AND runner_id=? AND status IN ('provisioning','running') AND lease_expires_at>?""",
                (now, job_id, runner_id, now),
            ))

    def pause_job(self, job_id: str, runner_id: str, *, cleanup_status: TerminalCleanup,
                  session_status: str, error_code: str | None = None) -> SandboxJob:
        if cleanup_status != "cleaned" or session_status not in PAUSE_SESSION_STATUSES:
            raise ValueError("expected verified cleanup and a pause session status")
        if error_code is not None and not _CODE.fullmatch(error_code):
            raise ValueError("expected a short error code, not exception or tool text")
        with self._write() as db:
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET status=CASE cancellation_requested WHEN 1 THEN 'cancelled' ELSE 'paused' END,
                   cleanup_status='cleaned', updated_at=?, finished_at=CASE cancellation_requested WHEN 1 THEN ? END,
                   session_status=CASE cancellation_requested WHEN 1 THEN 'cancelled' ELSE ? END,
                   error_code=CASE cancellation_requested WHEN 0 THEN ? END, lease_expires_at=NULL
                   WHERE job_id=? AND runner_id=? AND status IN ('provisioning','running') AND lease_expires_at>?
                   AND session_status IS NOT 'safety_halted' AND error_code IS NOT 'safety_watcher_halted'""",
                (now, now, session_status, error_code, job_id, runner_id, now),
            ))
            self._resolve_dependencies(db, now)
            return self._required(db, job_id)

    def resume_job(self, job_id: str, *, extra_steps: int = 0, extra_deadline_seconds: float = 0.0,
                   max_cost_usd: float | None = None, extra_tool_calls: int = 0) -> SandboxJob:
        _bounded_int(extra_tool_calls, 0, 10000, "extra_tool_calls")
        _bounded_int(extra_steps, 0, 2400, "extra_steps")
        if type(extra_deadline_seconds) not in (int, float) or not 0 <= extra_deadline_seconds <= 86400:
            raise ValueError("extra_deadline_seconds must be from 0 to 86400")
        with self._write() as db:
            job = self._required(db, job_id)
            if job.safety_quarantined:
                raise SandboxQueueError("cannot resume a safety-quarantined sandbox job")
            if job.status != "paused" or job.cleanup_status != "cleaned":
                raise SandboxQueueError("only a paused job with verified cleanup can be resumed")
            limits = job.request.limits
            limits = replace(limits, max_steps=limits.max_steps + extra_steps,
                             max_tool_calls=limits.max_tool_calls + extra_tool_calls,
                             deadline_seconds=limits.deadline_seconds + extra_deadline_seconds,
                             max_cost_usd=limits.max_cost_usd if max_cost_usd is None else max_cost_usd)
            db.execute(
                """UPDATE sandbox_jobs SET status='queued', cleanup_status='pending', updated_at=?, limits_json=?,
                   resume_count=resume_count+1, started_at=NULL, finished_at=NULL, runner_id=NULL, last_heartbeat_at=NULL,
                   lease_expires_at=NULL, sandbox_id=NULL, vm_id=NULL, session_status=NULL, error_code=NULL WHERE job_id=?""",
                (time.time(), _json(asdict(limits)), job_id),
            )
            return self._required(db, job_id)

    def complete_job(self, job_id: str, runner_id: str, *, status: TerminalStatus, cleanup_status: TerminalCleanup,
                     session_status: str | None = None, error_code: str | None = None) -> SandboxJob:
        if status not in ("completed", "failed", "cancelled") or cleanup_status not in (
            "cleaned", "cleanup_failed", "unknown",
        ):
            raise ValueError("expected terminal job state")
        if status == "completed" and (cleanup_status != "cleaned" or session_status != "completed"):
            raise ValueError("completed jobs require a completed model session and verified cleanup")
        if session_status is not None and session_status not in _SESSION_STATUSES:
            raise ValueError("invalid model session status")
        if error_code is not None and not _CODE.fullmatch(error_code):
            raise ValueError("expected a short error code, not exception or tool text")
        with self._write() as db:
            if self._required(db, job_id).safety_halted or session_status == "safety_halted" or error_code == "safety_watcher_halted":
                status, session_status, error_code = "failed", "safety_halted", "safety_watcher_halted"
            now = time.time()
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET status=?, cleanup_status=?, updated_at=?, finished_at=?,
                   session_status=?, error_code=?, lease_expires_at=NULL WHERE job_id=? AND runner_id=?
                   AND status IN ('provisioning','running') AND lease_expires_at>?""",
                (status, cleanup_status, now, now, session_status, error_code, job_id, runner_id, now),
            ))
            self._resolve_dependencies(db, now)
            return self._required(db, job_id)

    def recover_interrupted_jobs(self) -> list[SandboxJob]:
        """Classify expired jobs as failed/unknown, without changing any Hyper-V state."""
        with self._write() as db:
            now = time.time()
            ids = [row["job_id"] for row in db.execute(
                """UPDATE sandbox_jobs SET status='failed', cleanup_status='unknown', updated_at=?, finished_at=?,
                   error_code=CASE WHEN session_status='safety_halted' OR error_code='safety_watcher_halted'
                                   THEN 'safety_watcher_halted' ELSE 'interrupted_before_completion' END,
                   lease_expires_at=NULL
                   WHERE status IN ('provisioning','running') AND lease_expires_at<=? RETURNING job_id""",
                (now, now, now),
            )]
            self._resolve_dependencies(db, now)
            return [self._required(db, job_id) for job_id in ids]

    def record_verified_cleanup(self, job_id: str) -> SandboxJob:
        """Record evidence from a separately authorized and verified lifecycle operation."""
        with self._write() as db:
            self._changed(db.execute(
                """UPDATE sandbox_jobs SET cleanup_status='cleaned', updated_at=? WHERE job_id=?
                   AND status IN ('failed','cancelled') AND cleanup_status IN ('unknown','cleanup_failed')""",
                (time.time(), job_id),
            ))
            return self._required(db, job_id)
