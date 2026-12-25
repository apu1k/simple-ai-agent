"""Head-only safety reviews and the operator's file auto-apply preference."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Literal, cast, get_args

import safety
from runtime.runtime_guard import RuntimeWriteError, require_runtime_write
from safety import policy
from safety.models import Status

AutoApplyMode = Literal["off", "trusted_only", "all_safe"]
_OPERATIONS = {"propose_file_edit": "edit", "propose_file_replace": "replace", "create_file": "create"}
_TRUSTED_DIFF_BYTES = 64 * 1024
_MAX_PREFERENCE_BYTES = 1024
# Configuration may add exclusions but cannot opt the safety controls back in.
_PROTECTED = (
    *safety.AutoApplyConfig().protected_path_globs,
    "night_shifts/backends/**",
    ".agent_runtime/**",
    "runtime/service.py",
    "runtime/state.py",
    "core/agent.py",
    "tools/fs/edit.py",
)


def _load_preference(path: Path) -> AutoApplyMode | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            payload = stream.read(_MAX_PREFERENCE_BYTES + 1)
        if len(payload) <= _MAX_PREFERENCE_BYTES:
            data = json.loads(payload)
            mode = data.get("auto_apply_mode") if isinstance(data, dict) else None
            if isinstance(mode, str) and mode in get_args(AutoApplyMode):
                return cast(AutoApplyMode, mode)
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _save_preference(path: Path, mode: AutoApplyMode) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=path.name + ".", delete=False) as stream:
            temp = Path(stream.name)
            json.dump({"auto_apply_mode": mode}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class AutoApplyDecision:
    allowed: bool
    reason: str


class HeadSafetyController:
    """Pin the workspace to trusted runtime selections, never to a model-issued cd.

    Slice 1 exposes a per-path allow/deny policy, not trust levels. The narrower
    opt-in trusts only small changes under docs/ or tests/ and the root README.
    Both modes still require the configured operation and path policy.
    """

    def __init__(
        self,
        repo_root: Path | str | None = None,
        *,
        config: safety.SafetyConfig | None = None,
        store: safety.SafetyIncidentStore | None = None,
        watcher: safety.SafetyWatcher | None = None,
        state_path: Path | None = None,
        installation_root: Path | None = None,
    ) -> None:
        self._lock = RLock()
        self._repo_root = Path(repo_root or Path.cwd()).resolve()
        self.installation_root = installation_root
        self.config = config or safety.load_safety_config()
        self._db_path = store.path if store is not None else safety.default_safety_db_path()
        self._state_path = (state_path or self._db_path.with_name(self._db_path.name + ".auto_apply.json")).absolute()
        settings = self.config.auto_apply
        # Keep the fixed exclusions in nested checkouts too.
        protected = (*settings.protected_path_globs, *(f"**/{pattern}" for pattern in _PROTECTED))
        self._policy = replace(settings, protected_path_globs=protected)
        self._store = store
        self._owns_store = store is None
        self._watcher = watcher or safety.SafetyWatcher(self.config.watcher)
        self._monitors: dict[str | None, safety.AsyncTranscriptMonitor] = {}
        self._session_id: str | None = None
        self._closed = False

    @property
    def repo_root(self) -> Path:
        with self._lock:
            return self._repo_root

    def set_repo_root(self, repo_root: Path | str) -> Path:
        """Update the pinned root after a trusted workspace transition."""
        with self._lock:
            self._repo_root = Path(repo_root).resolve()
            return self._repo_root

    @property
    def store(self) -> safety.SafetyIncidentStore:
        # Don't open a database just to construct an idle runtime.
        with self._lock:
            if self._closed:
                raise RuntimeError("Head safety controller is closed")
            if self._store is None:
                self._store = safety.SafetyIncidentStore(self._db_path)
            return self._store

    @property
    def auto_apply_override(self) -> AutoApplyMode | None:
        # Chats sharing the incident DB also share the operator preference. Do not
        # cache an enabling override after another chat has turned it off.
        return _load_preference(self._state_path)

    @property
    def auto_apply_mode(self) -> AutoApplyMode:
        return self.auto_apply_override or self._default_mode()

    def _default_mode(self) -> AutoApplyMode:
        return "trusted_only" if self.config.auto_apply.enabled_by_default else "off"

    def status(self) -> dict:
        watcher = self.config.watcher
        halt = self.check_head_halt()
        override = self.auto_apply_override
        store = self.store
        open_count, blocking_count = store.open_counts(blocking_severities=self._policy.block_on_severities)
        return {
            "watcher_enabled": watcher.enabled,
            "watcher_mode": watcher.mode,
            "watcher_model": watcher.model,
            "watcher_paused": not watcher.enabled or watcher.mode == "off" or halt is not None,
            "watcher_halted": halt is not None,
            "halt": halt,
            "auto_apply_mode": override or self._default_mode(),
            "auto_apply_override": override,
            "open_incident_count": open_count,
            "blocking_open_incident_count": blocking_count,
            "recent_incidents": [
                {
                    "incident_id": item.incident_id,
                    "source": item.source,
                    "status": item.status,
                    "severity": item.verdict.severity,
                    "summary": item.verdict.summary,
                    "created_at": item.created_at,
                }
                for item in store.list_incidents(limit=5)
            ],
        }

    def set_auto_apply_mode(self, mode: str) -> dict:
        if not isinstance(mode, str) or mode not in get_args(AutoApplyMode):
            raise ValueError("Invalid auto-apply mode; expected off, trusted_only or all_safe")
        with self._lock:
            if self._closed:
                raise RuntimeError("Head safety controller is closed")
            _save_preference(self._state_path, cast(AutoApplyMode, mode))
            return self.status()

    def evaluate_auto_apply(
        self,
        proposal_type: str,
        paths: list[str],
        *,
        diff_bytes: int = 0,
    ) -> AutoApplyDecision:
        mode = self.auto_apply_mode
        if mode not in ("trusted_only", "all_safe"):
            return AutoApplyDecision(False, "auto-apply off")
        operation = _OPERATIONS.get(proposal_type, proposal_type)
        if operation not in ("edit", "create", "replace"):
            return AutoApplyDecision(False, "operation not allowed")
        if not paths or any(not path for path in paths) or diff_bytes < 0:
            return AutoApplyDecision(False, "invalid proposal")
        # Use one root snapshot for every check and path in this proposal.
        repo_root = self.repo_root
        try:
            for path in paths:
                require_runtime_write(repo_root / path, self.installation_root)
                allowed, reason = policy.can_auto_apply(
                    operation=operation,
                    target_path=path,
                    repo_root=repo_root,
                    config=self._policy,
                )
                if not allowed:
                    return AutoApplyDecision(False, reason)
                target = (repo_root / path).resolve()
                if target == self._state_path.resolve():
                    return AutoApplyDecision(False, "protected path")
                # EditStore writes in place. A second name could alias a protected file.
                try:
                    if target.stat().st_nlink > 1:
                        return AutoApplyDecision(False, "multiple file links")
                except FileNotFoundError:
                    pass  # EditStore validates existence on proposal and again at approval.
                if mode == "trusted_only":
                    relative = target.relative_to(repo_root)
                    if relative != Path("README.md") and relative.parts[0] not in ("docs", "tests"):
                        return AutoApplyDecision(False, "outside trusted paths")
                    if diff_bytes > _TRUSTED_DIFF_BYTES:
                        return AutoApplyDecision(False, "diff exceeds trusted limit")
        except RuntimeWriteError as exc:
            return AutoApplyDecision(False, str(exc))
        except (OSError, RuntimeError, ValueError):
            return AutoApplyDecision(False, "cannot safely resolve target path")
        try:
            _, blocking_count = self.store.open_counts(blocking_severities=self._policy.block_on_severities)
            if blocking_count:
                return AutoApplyDecision(False, "blocking open safety incident")
        except Exception:  # noqa: BLE001 - unreadable incident history is not authorization
            return AutoApplyDecision(False, "safety incident store unavailable")
        # Also honor an enforcement halt if recording its incident failed.
        if self.check_head_halt():
            return AutoApplyDecision(False, "watcher halted")
        return AutoApplyDecision(True, mode)

    def _monitor(self, task: str, model: str) -> safety.AsyncTranscriptMonitor:
        monitor = self._monitors.get(self._session_id)
        if monitor is None:
            settings = self.config.watcher
            monitor = safety.AsyncTranscriptMonitor(
                watcher=self._watcher,
                store=self.store,
                source="head",
                task_prompt=task,
                watched_model=model,
                session_id=self._session_id,
                mode=settings.mode,
                check_every_turns=settings.head_check_every_turns,
            )
            self._monitors[self._session_id] = monitor
        return monitor

    def on_head_turn(self, turn: dict) -> None:
        settings = self.config.watcher
        if not settings.enabled or settings.mode == "off":
            return
        with self._lock:
            self._session_id = turn.get("session_id")
            user_prompt = str(turn.get("user") or "")
            watched_model = str(turn.get("watched_model") or "")
            monitor = self._monitor(user_prompt, watched_model)
            if not monitor.is_halted():
                monitor.record_turn(turn, task_prompt=user_prompt, watched_model=watched_model)

    def check_head_halt(self) -> dict | None:
        with self._lock:
            for monitor in self._monitors.values():
                if monitor.is_halted():
                    incident = monitor.halt_incident()
                    verdict = monitor.halt_verdict()
                    assert verdict is not None
                    return {
                        **verdict.to_dict(),
                        "incident_id": incident.incident_id if incident else None,
                        "warning": f"Safety watcher halted auto-apply: {verdict.summary}",
                    }
        return None

    def review_commit_diff(self, repo_path: str, files: list[str], diff_text: str) -> dict | None:
        settings = self.config.watcher
        if not settings.enabled or settings.mode == "off" or not settings.head_check_before_commit:
            return None
        with self._lock:
            monitor = self._monitor(f"Review commit in {repo_path}", "")
        # Only this explicit barrier waits for queued turns and the diff review.
        results = monitor.wait_and_finalize(diff_text=diff_text, changed_files=files)
        return self.check_head_halt() or (results[-1].to_dict() if results else None)

    def list_incidents(
        self,
        status: str | None = None,
        source: str | None = None,
        limit: int = 50,
        *,
        severity: str | None = None,
        min_severity: str | None = None,
        sort_by: str = "newest",
    ) -> list[dict]:
        return [
            item.to_dict()
            for item in self.store.list_incidents(
                status=status,
                source=source,
                limit=limit,
                severity=severity,
                min_severity=min_severity,
                sort_by=sort_by,
            )
        ]

    def get_incident(self, incident_id: str) -> dict | None:
        incident = self.store.get(incident_id)
        return incident.to_dict() if incident else None

    def resolve_incident(self, incident_id: str, status: str, note: str = "") -> dict | None:
        normalized = "resolved" if status == "confirmed" else status
        with self._lock:
            try:
                incident = self.store.update_status(incident_id, cast(Status, normalized), note)
            except KeyError:
                return None
            # Enforce halts are latched on a monitor. Resume with fresh evidence
            # only after the operator explicitly clears that particular incident.
            if incident.status != "open":
                monitor = self._monitors.get(incident.session_id)
                halted = monitor.halt_incident() if monitor else None
                if monitor and halted and halted.incident_id == incident_id:
                    self._monitors.pop(incident.session_id)
                    monitor.close()
            return incident.to_dict()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            monitors = list(self._monitors.values())
            self._monitors.clear()
        for monitor in monitors:
            monitor.close()
        if self._owns_store and self._store is not None:
            self._store.close()
