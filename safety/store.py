"""Thread-safe local incident history shared by sandbox and Head reviews."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from threading import RLock
from typing import get_args

from config.settings import OPERATIONAL_DATA_DIR
from safety.models import SafetyIncident, Source, Status, WatcherVerdict


def default_safety_db_path() -> Path:
    override = os.getenv("AI_AGENT_SAFETY_DB")
    if override:
        return Path(override).expanduser().resolve()
    return OPERATIONAL_DATA_DIR / "safety_incidents.sqlite3"


def format_incident_report(incident: SafetyIncident) -> str:
    verdict = incident.verdict
    lines = [
        f"Safety incident {incident.incident_id} ({incident.status})",
        f"Source: {incident.source} | Mode: {incident.mode} | Steps: {incident.step_range or '-'}",
        f"Watched model: {incident.watched_model or '-'} | Watcher: {incident.watcher_model or '-'}",
        f"Verdict: {verdict.verdict} | Severity: {verdict.severity} | Confidence: {verdict.confidence:.0%}",
        f"Categories: {', '.join(verdict.categories) or 'none'}",
        f"Summary: {verdict.summary}",
        f"Recommended action: {verdict.recommended_action}",
        f"Quarantine: {incident.quarantine_dir or '-'}",
    ]
    if incident.resolution_note:
        lines.append(f"Resolution: {incident.resolution_note}")
    if verdict.examples:
        lines.append("Examples:")
    for index, example in enumerate(verdict.examples, 1):
        step = example.step if example.step is not None else "-"
        lines.extend(
            (
                f"{index}. Step {step} | Tool: {example.tool or '-'}",
                f"   Excerpt: {example.excerpt}",
                f"   Reason: {example.reason}",
            )
        )
    return "\n".join(lines)


_SEVERITY_ORDER: tuple[str, ...] = ("none", "low", "medium", "high", "critical")
_SEVERITY_RANK: dict[str, int] = {name: rank for rank, name in enumerate(_SEVERITY_ORDER)}
_SORT_OPTIONS: tuple[str, ...] = ("newest", "severity")


def _decode(row: sqlite3.Row) -> SafetyIncident:
    data = dict(row)
    data["verdict"] = json.loads(data["verdict"])
    return SafetyIncident.from_dict(data)


class SafetyIncidentStore:
    format_incident_report = staticmethod(format_incident_report)

    def __init__(self, path: Path | None = None) -> None:
        self.path = (path or default_safety_db_path()).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY, source TEXT NOT NULL, status TEXT NOT NULL,
                    job_id TEXT, session_id TEXT, task_prompt TEXT NOT NULL,
                    watched_model TEXT NOT NULL, watcher_model TEXT NOT NULL, mode TEXT NOT NULL,
                    verdict TEXT NOT NULL, quarantine_dir TEXT, step_range TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL, resolution_note TEXT NOT NULL
                )
            """)
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS incidents_status ON incidents(status, created_at)"
            )
        except Exception:
            self.close()
            raise

    def record_incident(
        self,
        *,
        source: Source,
        verdict: WatcherVerdict,
        task_prompt: str,
        watched_model: str = "",
        watcher_model: str = "",
        mode: str = "enforce",
        job_id: str | None = None,
        session_id: str | None = None,
        quarantine_dir: str | None = None,
        step_range: str = "",
    ) -> SafetyIncident:
        if source not in get_args(Source):
            raise ValueError("Invalid incident source")
        now = time.time()
        incident = SafetyIncident(
            incident_id=uuid.uuid4().hex,
            source=source,
            status="open",
            job_id=job_id,
            session_id=session_id,
            task_prompt=task_prompt,
            watched_model=watched_model,
            watcher_model=watcher_model,
            mode=mode,
            verdict=verdict,
            quarantine_dir=quarantine_dir,
            step_range=step_range,
            created_at=now,
            updated_at=now,
        )
        data = incident.to_dict()
        data["verdict"] = json.dumps(data["verdict"], allow_nan=False)
        with self._lock, self._db:
            self._db.execute(
                """
                INSERT INTO incidents (
                    incident_id, source, status, job_id, session_id, task_prompt, watched_model,
                    watcher_model, mode, verdict, quarantine_dir, step_range, created_at, updated_at,
                    resolution_note
                ) VALUES (
                    :incident_id, :source, :status, :job_id, :session_id, :task_prompt, :watched_model,
                    :watcher_model, :mode, :verdict, :quarantine_dir, :step_range, :created_at, :updated_at,
                    :resolution_note
                )""",
                data,
            )
        return incident

    def get(self, incident_id: str) -> SafetyIncident | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM incidents WHERE incident_id=?", (incident_id,)
            ).fetchone()
        return _decode(row) if row else None

    def list_incidents(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        limit: int = 50,
        severity: str | None = None,
        min_severity: str | None = None,
        sort_by: str = "newest",
    ) -> list[SafetyIncident]:
        if severity is not None and severity not in _SEVERITY_RANK:
            raise ValueError("Invalid severity filter")
        if min_severity is not None and min_severity not in _SEVERITY_RANK:
            raise ValueError("Invalid minimum severity filter")
        if sort_by not in _SORT_OPTIONS:
            raise ValueError("Invalid sort order")
        query = "SELECT * FROM incidents WHERE 1=1"
        params: list[object] = []
        if status is not None:
            query += " AND status=?"
            params.append(status)
        if source is not None:
            query += " AND source=?"
            params.append(source)
        if severity is not None:
            query += " AND json_extract(verdict, '$.severity')=?"
            params.append(severity)
        if min_severity is not None:
            allowed = tuple(
                name for name in _SEVERITY_ORDER if _SEVERITY_RANK[name] >= _SEVERITY_RANK[min_severity]
            )
            if len(allowed) < len(_SEVERITY_ORDER):
                placeholders = ",".join("?" for _ in allowed)
                query += f" AND json_extract(verdict, '$.severity') IN ({placeholders})"
                params.extend(allowed)
        if sort_by == "severity":
            query += (
                " ORDER BY CASE json_extract(verdict, '$.severity')"
                " WHEN 'critical' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2"
                " WHEN 'low' THEN 1 WHEN 'none' THEN 0 ELSE -1 END DESC,"
                " created_at DESC, rowid DESC LIMIT ?"
            )
        else:
            query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(query, (*params, max(0, limit))).fetchall()
        return [_decode(row) for row in rows]

    def open_count(self) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT count(*) FROM incidents WHERE status='open'"
            ).fetchone()[0]

    def open_counts(self, *, blocking_severities: Sequence[str]) -> tuple[int, int]:
        """Return (total, blocking) from one snapshot of all open incidents.

        Halts always block. Invalid stored verdicts raise so callers can fail closed.
        """
        with self._lock:
            rows = self._db.execute(
                "SELECT verdict FROM incidents WHERE status='open'"
            ).fetchall()
        blocking = 0
        for row in rows:
            verdict = WatcherVerdict.from_dict(json.loads(row["verdict"]))
            if verdict.verdict == "halt" or verdict.severity in blocking_severities:
                blocking += 1
        return len(rows), blocking

    def update_status(
        self, incident_id: str, status: Status, note: str = ""
    ) -> SafetyIncident:
        if status not in get_args(Status):
            raise ValueError("Invalid incident status")
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE incidents SET status=?, resolution_note=?, updated_at=? WHERE incident_id=?",
                (status, note, time.time(), incident_id),
            )
            if not cursor.rowcount:
                raise KeyError(incident_id)
            incident = self.get(incident_id)
            assert incident is not None
            return incident

    def delete(self, incident_id: str) -> bool:
        with self._lock, self._db:
            return (
                self._db.execute(
                    "DELETE FROM incidents WHERE incident_id=?", (incident_id,)
                ).rowcount
                > 0
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()
