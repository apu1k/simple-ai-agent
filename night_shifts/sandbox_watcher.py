"""Async Safety Watcher bridge and quarantine bundle helpers for Sandbox jobs."""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Protocol

from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_profile import PreviewError
from night_shifts.gate_b_runner import GateBRunError, _safe_rel_path
from safety import (
    AsyncTranscriptMonitor,
    SafetyIncidentStore,
    SafetyWatcher,
    load_safety_config,
)

# Independent budgets keep a large patch from crowding out other change types.
_EVIDENCE_BUDGETS = {"patch": 96_000, "changed": 32_000, "untracked": 32_000, "deleted": 12_000}
_MAX_SUMMARY_BYTES = 2 * 1024 * 1024
_MAX_FILE_EXCERPT_BYTES = 4096
_MAX_PATHS_PER_KIND = 128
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


def _excerpt(source: Directory, parts: tuple[str, ...], limit: int) -> str:
    try:
        with ExitStack() as stack:
            for part in parts[:-1]:
                source = stack.enter_context(source.child(part))
            with source.file(parts[-1]) as stream:
                raw = stream.read(limit + 1)
    except (OSError, PreviewError):
        return "[payload unavailable]"
    if b"\0" in raw:
        return "[binary payload]"
    return raw[:limit].decode("utf-8", errors="replace") + ("\n[excerpt truncated]" if len(raw) > limit else "")


def collect_review_diff(review_dir: Path) -> tuple[str, list[str]]:
    """Use only the Gate B inventory and bounded, link-safe review payload reads."""
    parts: dict[str, list[str]] = {kind: [] for kind in _EVIDENCE_BUDGETS}
    budgets = _EVIDENCE_BUDGETS.copy()
    paths: dict[str, list[str]] = {kind: [] for kind in parts}
    truncated: set[str] = set()

    def add(kind: str, header: str, source: Directory | None, payload: tuple[str, ...] = ()) -> str:
        remaining = budgets[kind] - len(header)
        if remaining <= 0:
            truncated.add(kind)
            return ""
        limit = remaining if kind == "patch" else min(remaining, _MAX_FILE_EXCERPT_BYTES)
        text = _excerpt(source, payload, limit)[:remaining] if source is not None else ""
        parts[kind].append(header + text)
        budgets[kind] -= len(header) + len(text)
        return text

    try:
        with open_directory(review_dir.absolute()) as root:
            with root.file("summary.json") as stream:
                raw = stream.read(_MAX_SUMMARY_BYTES + 1)
            if len(raw) > _MAX_SUMMARY_BYTES:
                return "[Gate B inventory exceeds watcher size limit]", []
            summary = json.loads(raw)
            records = summary.get("sources") if isinstance(summary, dict) else None
            if not isinstance(records, list) or len(records) > 32:
                return "[Invalid Gate B inventory]", []
            with root.child("sources") as sources:
                seen: set[str] = set()
                for item in records:
                    name = item.get("source") if isinstance(item, dict) else None
                    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or name in seen:
                        continue
                    seen.add(name)
                    with ExitStack() as stack:
                        try:
                            source = stack.enter_context(sources.child(name))
                        except (OSError, PreviewError):
                            continue
                        if item.get("kind") == "git":
                            if item.get("patch_file") == f"sources/{name}/changes.patch" and item.get("patch_bytes"):
                                patch = add("patch", f"\n=== {name}: changes.patch ===\n", source, ("changes.patch",))
                                for line in patch.splitlines():
                                    if line.startswith("+++ b/"):
                                        if len(paths["patch"]) >= _MAX_PATHS_PER_KIND:
                                            truncated.add("patch")
                                            break
                                        paths["patch"].append(f"{name}:{line[6:1030]}")
                            groups = (("untracked", "untracked_files"),)
                        elif item.get("kind") == "folder":
                            groups = (("changed", "changed_files"), ("deleted", "deleted_files"))
                        else:
                            continue
                        for kind, key in groups:
                            inventory = item.get(key)
                            if not isinstance(inventory, list):
                                continue
                            room = _MAX_PATHS_PER_KIND - len(paths[kind])
                            if len(inventory) > room:
                                truncated.add(kind)
                            for path in inventory[:room]:
                                try:
                                    components = _safe_rel_path(path)
                                except GateBRunError:
                                    continue
                                paths[kind].append(f"{name}:{path}")
                                add(kind, f"\n=== {name}: {kind}/{path} ===\n",
                                    source if kind != "deleted" else None, (kind, *components))
    except (OSError, PreviewError, ValueError, RecursionError):
        return "[Gate B review evidence unavailable]", []

    # Inventory and excerpts for non-patch changes precede patches in the review.
    order = ("deleted", "changed", "untracked", "patch")
    text = "".join(part for kind in order for part in parts[kind])
    if truncated:
        text += "\n[Watcher evidence limits reached: " + ", ".join(sorted(truncated)) + "]"
    return text, list(dict.fromkeys(path for kind in order for path in paths[kind]))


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
