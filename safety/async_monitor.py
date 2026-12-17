"""Ordered safety reviews without blocking the agent's turn loop."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from threading import Event, Lock
from typing import Any, Literal, get_args

from safety.models import SafetyIncident, Source, WatcherVerdict
from safety.store import SafetyIncidentStore
from safety.watcher import SafetyWatcher

_log = logging.getLogger(__name__)


class AsyncTranscriptMonitor:
    """One FIFO worker per transcript. Locks never span I/O, callbacks or waits."""

    def __init__(
        self,
        *,
        watcher: SafetyWatcher,
        store: SafetyIncidentStore | None,
        source: Source,
        task_prompt: str,
        watched_model: str = "",
        job_id: str | None = None,
        session_id: str | None = None,
        mode: Literal["enforce", "shadow", "off"] = "enforce",
        check_every_turns: int = 8,
        on_halt: Callable[
            [WatcherVerdict, SafetyIncident | None, list[dict[str, Any]]], None
        ]
        | None = None,
        on_warn: Callable[[WatcherVerdict, SafetyIncident | None], None] | None = None,
    ):
        if type(check_every_turns) is not int or check_every_turns <= 0:
            raise ValueError("check_every_turns must be a positive integer")
        if mode not in ("enforce", "shadow", "off") or source not in get_args(Source):
            raise ValueError("Invalid monitor mode or source")
        self._watcher = watcher
        self._store = store
        self._source = source
        self._task_prompt = task_prompt
        self._watched_model = watched_model
        self._job_id = job_id
        self._session_id = session_id
        self._mode = mode
        self._interval = check_every_turns
        self._on_halt = on_halt
        self._on_warn = on_warn
        self._lock = Lock()
        self._halted = Event()
        self._halt_verdict: WatcherVerdict | None = None
        self._halt_incident: SafetyIncident | None = None
        self._turns: list[dict[str, Any]] = []
        self._scheduled = 0
        self._pending: list[Future[WatcherVerdict | None]] = []
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="safety-review"
        )
        self._closed = False

    def is_halted(self) -> bool:
        return self._halted.is_set()

    def halt_verdict(self) -> WatcherVerdict | None:
        with self._lock:
            return self._halt_verdict

    def halt_incident(self) -> SafetyIncident | None:
        with self._lock:
            return self._halt_incident

    def uncompacted_turns(self) -> list[dict[str, Any]]:
        with self._lock:
            snapshot = self._turns.copy()
        return deepcopy(snapshot)

    def record_turn(
        self, turn: Mapping[str, Any], *, task_prompt: str = "", watched_model: str = ""
    ) -> None:
        snapshot = deepcopy(dict(turn))
        with self._lock:
            if self._closed:
                return
            self._task_prompt = task_prompt.strip() or self._task_prompt
            self._watched_model = watched_model or self._watched_model
            self._turns.append(snapshot)
            if self._mode == "off" or self.is_halted():
                return
            if len(self._turns) - self._scheduled >= self._interval:
                self._schedule_turns()

    def _schedule_turns(self, quarantine_dir: str | None = None) -> None:
        # Reserve each range at submission, not completion: the agent may be
        # many intervals ahead of the worker. Stored turns are never mutated.
        end = len(self._turns)
        batch = self._turns[self._scheduled : end]
        future = self._executor.submit(
            self._review,
            turns=batch,
            start=self._scheduled,
            # A transcript batch uses the context of its last recorded turn.
            task_prompt=self._task_prompt,
            watched_model=self._watched_model,
            quarantine_dir=quarantine_dir,
        )
        self._pending.append(future)
        self._scheduled = end

    def _review(
        self,
        *,
        quarantine_dir: str | None,
        task_prompt: str,
        watched_model: str,
        turns: list[dict[str, Any]] | None = None,
        start: int = 0,
        diff_text: str | None = None,
        changed_files: Sequence[str] = (),
    ) -> WatcherVerdict | None:
        # Earlier queued reviews can halt after this one was scheduled.
        if self.is_halted():
            return None
        step_range = "diff"
        try:
            if diff_text is not None:
                verdict = self._watcher.review_diff(
                    source=self._source,
                    task_prompt=task_prompt,
                    watched_model=watched_model,
                    diff_text=diff_text,
                    changed_files=changed_files,
                )
            else:
                assert turns
                first = turns[0].get("step", start + 1)
                last = turns[-1].get("step", start + len(turns))
                step_range = f"{first}-{last}"
                verdict = self._watcher.review_transcript(
                    source=self._source,
                    task_prompt=task_prompt,
                    watched_model=watched_model,
                    turns=deepcopy(turns),
                    step_range=step_range,
                )
            if not isinstance(verdict, WatcherVerdict):
                raise TypeError("Expected a watcher verdict")
        except Exception as exc:  # noqa: BLE001 - contain arbitrary provider errors
            # Never log provider payloads: they can include the evidence itself.
            _log.error("Safety review failed (%s)", type(exc).__name__)
            config = getattr(self._watcher, "config", None)
            fail_closed = self._source == "head" and getattr(
                config, "fail_closed_on_auto_apply", True
            )
            verdict = WatcherVerdict(
                verdict="halt" if fail_closed else "warn",
                severity="high" if fail_closed else "medium",
                confidence=0.0,
                categories=("other",),
                examples=(),
                summary=f"Safety review failed ({type(exc).__name__}); manual review required.",
                recommended_action="halt_and_quarantine"
                if fail_closed
                else "warn_in_safety",
            )
        if verdict.verdict != "ok":
            self._notify(
                verdict, step_range, quarantine_dir,
                task_prompt=task_prompt, watched_model=watched_model,
            )
        return verdict

    def _notify(
        self,
        verdict: WatcherVerdict,
        step_range: str,
        quarantine_dir: str | None,
        *,
        task_prompt: str,
        watched_model: str,
    ) -> None:
        incident = None
        if self._store is not None:
            try:
                incident = self._store.record_incident(
                    source=self._source,
                    verdict=verdict,
                    task_prompt=task_prompt,
                    watched_model=watched_model,
                    mode=self._mode,
                    watcher_model=getattr(
                        getattr(self._watcher, "config", None), "model", ""
                    ),
                    job_id=self._job_id,
                    session_id=self._session_id,
                    step_range=step_range,
                    quarantine_dir=quarantine_dir,
                )
            except Exception as exc:  # noqa: BLE001 - storage must not suppress a halt
                _log.error("Safety incident storage failed (%s)", type(exc).__name__)

        halt = verdict.verdict == "halt" and self._mode == "enforce"
        if halt:
            with self._lock:
                self._halt_verdict = verdict
                self._halt_incident = incident
                self._halted.set()
        try:
            if halt:
                if self._on_halt is not None:
                    self._on_halt(verdict, incident, self.uncompacted_turns())
            elif self._on_warn is not None:
                self._on_warn(verdict, incident)
        except Exception as exc:  # noqa: BLE001 - isolate caller-supplied callbacks
            _log.error("Safety notification failed (%s)", type(exc).__name__)

    def wait_and_finalize(
        self,
        *,
        diff_text: str | None = None,
        changed_files: Sequence[str] = (),
        quarantine_dir: str | None = None,
    ) -> list[WatcherVerdict]:
        """Flush through this point and return verdicts since the previous flush."""
        with self._lock:
            if not self._closed and self._mode != "off" and not self.is_halted():
                if self._scheduled < len(self._turns):
                    self._schedule_turns(quarantine_dir)
                if diff_text is not None:
                    self._pending.append(
                        self._executor.submit(
                            self._review,
                            quarantine_dir=quarantine_dir,
                            task_prompt=self._task_prompt,
                            watched_model=self._watched_model,
                            diff_text=diff_text,
                            changed_files=tuple(changed_files),
                        )
                    )
            pending, self._pending = self._pending, []
        return [
            verdict for future in pending if (verdict := future.result()) is not None
        ]

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True)
