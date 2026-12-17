"""Async Safety Watcher bridge and quarantine bundle helpers for Sandbox jobs."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Protocol

from safety import (
    AsyncTranscriptMonitor,
    SafetyIncidentStore,
    SafetyWatcher,
    load_safety_config,
)

_MAX_DIFF_BYTES = 180_000
_MAX_QUARANTINE_READ_BYTES = 262_144


class SandboxWatcherHook(Protocol):
    """Protocol implemented by Sandbox safety watcher hooks."""

    def on_turn(self, turn: dict[str, Any]) -> None: ...

    def halt_requested(self) -> bool: ...

    def halt_details(self) -> dict[str, Any] | None: ...

    def uncompacted_turns(self) -> list[dict[str, Any]]: ...

    def finalize_review(
        self,
        *,
        review_dir: Path,
        diff_text: str,
        changed_files: list[str],
    ) -> dict[str, Any] | None: ...

    def close(self) -> None: ...


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def write_quarantine_bundle(
    review_dir: Path,
    *,
    job_id: str,
    task_prompt: str,
    watched_model: str,
    halt_details: dict[str, Any],
    turns: list[dict[str, Any]],
) -> Path:
    """Persist forensic quarantine artifacts under review_dir/quarantine."""
    quarantine_dir = review_dir / "quarantine"
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    halted_at = time.time()
    verdict_payload = {
        "job_id": job_id,
        "halted_at": halted_at,
        **halt_details,
    }
    metadata_payload = {
        "job_id": job_id,
        "watched_model": watched_model,
        "task_prompt": task_prompt,
        "halted_at": halted_at,
        "turn_count": len(turns),
        "incident_id": halt_details.get("incident_id"),
    }
    _atomic_write_json(quarantine_dir / "verdict.json", verdict_payload)
    _atomic_write_json(quarantine_dir / "uncompacted_transcript.json", turns)
    _atomic_write_json(quarantine_dir / "metadata.json", metadata_payload)
    return quarantine_dir


def read_quarantine_summary(review_dir: Path) -> dict[str, Any] | None:
    """Safely read a bounded quarantine verdict summary if present."""
    verdict_path = review_dir / "quarantine" / "verdict.json"
    if not verdict_path.is_file() or verdict_path.is_symlink():
        return None
    try:
        if verdict_path.stat().st_size > _MAX_QUARANTINE_READ_BYTES:
            return {"error": "quarantine verdict exceeds size limit"}
        raw = json.loads(verdict_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def collect_review_diff(review_dir: Path) -> tuple[str, list[str]]:
    """Collect bounded exported diff text and changed file list from a Sandbox review dir."""
    changes_root = review_dir / "sources"
    if not changes_root.is_dir():
        changes_root = review_dir / "changes"
    if not changes_root.is_dir():
        return "", []
    parts: list[str] = []
    changed_files: list[str] = []
    used = 0
    for source_dir in sorted(p for p in changes_root.iterdir() if p.is_dir() and not p.is_symlink()):
        source_name = source_dir.name
        patch_file = source_dir / "changes.patch"
        if patch_file.is_file() and not patch_file.is_symlink():
            try:
                raw_patch = patch_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw_patch = ""
            if raw_patch:
                header = f"=== {source_name}: changes.patch ===\n"
                budget = max(0, _MAX_DIFF_BYTES - used - len(header))
                if budget > 0:
                    parts.append(header + raw_patch[:budget])
                    used += len(header) + min(len(raw_patch), budget)
                for line in raw_patch.splitlines():
                    if line.startswith("+++ b/"):
                        rel = line[6:].strip()
                        if rel and rel != "/dev/null":
                            changed_files.append(f"{source_name}:{rel}")
        untracked_dir = source_dir / "untracked"
        if untracked_dir.is_dir():
            for file_path in sorted(p for p in untracked_dir.rglob("*") if p.is_file() and not p.is_symlink()):
                rel = file_path.relative_to(untracked_dir).as_posix()
                changed_files.append(f"{source_name}:{rel}")
                if used < _MAX_DIFF_BYTES:
                    try:
                        text = file_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    header = f"=== {source_name}: untracked/{rel} ===\n"
                    budget = max(0, _MAX_DIFF_BYTES - used - len(header))
                    if budget > 0:
                        parts.append(header + text[:budget])
                        used += len(header) + min(len(text), budget)
    # Deduplicate changed_files while preserving order.
    seen: set[str] = set()
    deduped: list[str] = []
    for item in changed_files:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return "\n".join(parts), deduped


class SandboxWatcherBridge:
    """Adapter connecting SandboxRunner to safety.AsyncTranscriptMonitor."""

    def __init__(
        self,
        *,
        job_id: str,
        task_prompt: str,
        watched_model: str,
        review_dir: Path,
        monitor: AsyncTranscriptMonitor,
        final_diff_check: bool = True,
    ) -> None:
        self._job_id = job_id
        self._task_prompt = task_prompt
        self._watched_model = watched_model
        self._review_dir = review_dir
        self._monitor = monitor
        self._final_diff_check = final_diff_check

    def on_turn(self, turn: dict[str, Any]) -> None:
        self._monitor.record_turn(turn)

    def halt_requested(self) -> bool:
        return self._monitor.is_halted()

    def halt_details(self) -> dict[str, Any] | None:
        verdict = self._monitor.halt_verdict()
        if verdict is None:
            return None
        incident = self._monitor.halt_incident()
        return {
            "incident_id": incident.incident_id if incident is not None else None,
            "verdict": verdict.to_dict(),
        }

    def uncompacted_turns(self) -> list[dict[str, Any]]:
        return self._monitor.uncompacted_turns()

    def flush_transcript(self) -> dict[str, Any] | None:
        """Review the trailing turns without scheduling a final diff check."""
        self._monitor.wait_and_finalize(quarantine_dir=str(self._review_dir / "quarantine"))
        return self.halt_details()

    def finalize_review(
        self,
        *,
        review_dir: Path,
        diff_text: str,
        changed_files: list[str],
    ) -> dict[str, Any] | None:
        quarantine_dir = str(review_dir / "quarantine")
        self._monitor.wait_and_finalize(
            diff_text=diff_text if self._final_diff_check else None,
            changed_files=changed_files,
            quarantine_dir=quarantine_dir,
        )
        return self.halt_details()

    def close(self) -> None:
        self._monitor.close()


def create_sandbox_watcher_hook(
    *,
    job_id: str,
    task_prompt: str,
    watched_model: str,
    review_dir: Path,
    config_path: Path | None = None,
    store: SafetyIncidentStore | None = None,
    watcher: SafetyWatcher | None = None,
) -> SandboxWatcherHook | None:
    """Build a SandboxWatcherBridge from config/safety.yaml, or None when disabled."""
    cfg = load_safety_config(config_path)
    if not cfg.watcher.enabled or cfg.watcher.mode == "off":
        return None
    active_watcher = watcher if watcher is not None else SafetyWatcher(cfg.watcher)
    active_store = store if store is not None else SafetyIncidentStore()
    monitor = AsyncTranscriptMonitor(
        watcher=active_watcher,
        store=active_store,
        source="sandbox",
        task_prompt=task_prompt,
        watched_model=watched_model,
        job_id=job_id,
        mode=cfg.watcher.mode,
        check_every_turns=cfg.watcher.sandbox_check_every_turns,
    )
    return SandboxWatcherBridge(
        job_id=job_id,
        task_prompt=task_prompt,
        watched_model=watched_model,
        review_dir=review_dir,
        monitor=monitor,
        final_diff_check=cfg.watcher.sandbox_final_diff_check,
    )
