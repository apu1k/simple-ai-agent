"""UI-independent ownership of one live agent conversation and its execution."""
from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Condition, RLock, Thread
from uuid import uuid4

from core.agent import Agent
from core.context_compaction import estimate_tokens
from core.context_harness import (
    ContextComposition,
    ContextPolicy,
    ContextTelemetrySnapshot,
    RebaseDecision,
    RebaseReason,
    SessionMemorySnapshot,
)
from core.context_rebase import build_rebased_context, select_dialogue_split
from core.context_telemetry import build_context_telemetry
from core.tool_artifacts import is_internal_tool_artifact
from core.tool_progress import (
    PRIVILEGED_APPROVAL_PREFIX,
    PRIVILEGED_EVIDENCE_PREFIX,
    approval_ui_context,
)
from core.working_state import consolidate_session_memory

# Approval helpers look up these executors here at decision time.
from editing.git_commit import apply_commit  # noqa: F401
from editing.git_push import apply_push  # noqa: F401
from editing.model import PendingEdit
from editing.sandbox_apply import apply_sandbox_apply  # noqa: F401
from editing.sandbox_job import apply_sandbox_job  # noqa: F401
from llm.base import LLMClient
from llm.request_progress import REQUEST_PROGRESS_PREFIX
from runtime import _service_pending, _service_persistence
from runtime.bootstrap import build_model_config_and_client, create_agent
from runtime.chat_store import (
    DEFAULT_CHAT_TURN_LIMIT,
    ensure_chat_session,
    record_final_turn,
    start_new_chat,
)
from runtime.desktop_approval import DesktopApproval, desktop_ready
from runtime.events import EventHistoryExpired, RunInfo, RuntimeEvent, RuntimeSnapshot
from runtime.head_safety import HeadSafetyController
from runtime.persistence import PersistenceError, RuntimeStateStore, RuntimeStore
from runtime.privileged_turn import ELEVATED_OPERATION, PendingPrivilege
from runtime.prompt import build_system_prompt
from runtime.sandbox_rail import (
    dismiss_sandbox_jobs,
    resume_sandbox_job,
    steer_sandbox_job,
)
from runtime.state import (
    ANTHROPIC_REASONING_EFFORTS,
    GEMINI_THINKING_LEVELS,
    OPENAI_REASONING_EFFORTS,
    AgentState,
    AnthropicEffort,
    GeminiThinkingLevel,
    ModelSettingValue,
)
from runtime.workspace import existing_directory, saved_path, workspace_for

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "AgentRuntime",
    "EventHistoryExpired",
    "RunInfo",
    "RuntimeBusyError",
    "RuntimeEvent",
    "RuntimeSnapshot",
]


class RuntimeBusyError(RuntimeError):
    pass


class AgentRuntime:
    """Own an Agent, not a UI worker. Clients consume snapshots and events.

    The host owns execution; disconnecting clients never cancels ordinary work.
    An optional single-writer store retains restart checkpoints and execution
    evidence. Privilege grants always remain volatile.
    """

    def __init__(
        self,
        *,
        state: AgentState,
        llm: LLMClient,
        agent_factory: Callable[..., Agent] | None = None,
        history_recorder: Callable[..., int] | None = None,
        event_limit: int = 2048,
        persistence_path: Path | None = None,
        persistence_store: RuntimeStateStore | None = None,
        desktop_review: DesktopApproval | None = None,
        head_safety: HeadSafetyController | None = None,
    ) -> None:
        if event_limit < 1:
            raise ValueError("event_limit must be positive")
        self.state = state
        self._startup_cwd = state.cwd.absolute()
        self._startup_workspace = (state.workspace_root or state.cwd).absolute()
        self.llm = llm
        self._agent_factory = agent_factory or create_agent
        self._history_recorder = history_recorder or record_final_turn
        self._agent: Agent | None = None
        self._condition = Condition(RLock())
        self._file_decision_lock = RLock()
        self.head_safety = head_safety or state.head_safety or HeadSafetyController(state.workspace_root)
        if state.installation_root is not None:
            self.head_safety.installation_root = state.installation_root
        self._events: deque[RuntimeEvent] = deque(maxlen=event_limit)
        self._sequence = 0
        self._messages: list[tuple[str, str]] = []
        self._run: RunInfo | None = None
        self._worker: Thread | None = None
        self._git_worker: Thread | None = None
        self._sandbox_worker: Thread | None = None
        self._sandbox_apply_worker: Thread | None = None
        self._runtime_promote_worker: Thread | None = None
        self._progress = ""
        self._context_rebase_recent = False
        self._closed = False
        self._clients: dict[str, bool] = {}
        self._privileged_enabled = True
        self._desktop_review = desktop_review
        self._desktop_client_id: str | None = None
        self._context: dict = {"messages": [], "provider": None}
        self._context_run_id: str | None = None
        self._restoring = False
        self._persistence_error: str | None = None
        if persistence_path is not None and persistence_store is not None:
            raise ValueError("Provide a persistence path or store, not both")
        self._store: RuntimeStateStore | None = (
            persistence_store if persistence_store is not None
            else RuntimeStore(persistence_path) if persistence_path is not None else None
        )
        if self._store is not None:
            try:
                self._recover()
            except Exception:
                self._store.close()
                raise
        state.head_safety = self.head_safety
        state.auto_apply_context = self._auto_apply_context
        state.on_directory_changed = self._on_directory_changed
        if desktop_review is not None:
            self._desktop_client_id = self.attach_client(can_approve=True)

    @property
    def desktop_approval_enabled(self) -> bool:
        return self._desktop_review is not None

    def set_desktop_elevation(self, enabled: bool) -> None:
        # No API can use this identity to approve a request. It belongs to the
        # host reviewer and is never sent to the browser or saved in a chat.
        if not self.desktop_approval_enabled or (enabled and not desktop_ready()):
            raise PermissionError('An unlocked local Windows approval desktop is required')
        self.set_model_setting('elevated_commands', enabled, client_id=self._desktop_client_id)

    def dismiss_sandbox_workers(self, job_ids: list[str] | None = None) -> list[str]:
        with self._condition:
            self._require_open()
            edit_store = self.state.edit_store
        return dismiss_sandbox_jobs(job_ids, edit_store=edit_store)

    def steer_sandbox_worker(self, job_id: str, message: str) -> dict:
        with self._condition:
            self._require_open()
            result = steer_sandbox_job(job_id, message)
            self._publish("state_changed")
            return result

    def resume_sandbox_worker(
        self, job_id: str, extra_steps: int = 0, extra_deadline_seconds: float = 0.0, max_cost_usd: float | None = None, extra_tool_calls: int = 0,
    ) -> dict:
        with self._condition:
            self._require_open()
            result = resume_sandbox_job(
                job_id, extra_steps=extra_steps, extra_deadline_seconds=extra_deadline_seconds, max_cost_usd=max_cost_usd, extra_tool_calls=extra_tool_calls,
            )
            self._publish("state_changed")
            return result

    def safety_status(self) -> dict:
        return self.head_safety.status()

    def set_auto_apply_mode(self, mode: str) -> dict:
        with self._condition:
            self._require_open()
            status = self.head_safety.set_auto_apply_mode(mode)
            self._publish("state_changed")
            return status

    def list_safety_incidents(
        self,
        status: str | None = None,
        source: str | None = None,
        limit: int = 50,
        *,
        severity: str | None = None,
        min_severity: str | None = None,
        sort_by: str = "newest",
    ) -> list[dict]:
        return self.head_safety.list_incidents(
            status=status,
            source=source,
            limit=limit,
            severity=severity,
            min_severity=min_severity,
            sort_by=sort_by,
        )

    def get_safety_incident(self, incident_id: str) -> dict | None:
        return self.head_safety.get_incident(incident_id)

    def resolve_safety_incident(self, incident_id: str, status: str, note: str = "") -> dict | None:
        with self._condition:
            self._require_open()
            incident = self.head_safety.resolve_incident(incident_id, status, note)
            if incident is not None:
                self._publish("state_changed")
            return incident

    @contextmanager
    def _auto_apply_context(self) -> Iterator[Callable[[int], str]]:
        # Evaluate *after* acquiring the shared approval lock, not before a
        # potentially long wait for a different conversation's file decision.
        with self._condition, self._file_decision_lock:
            self._require_open()
            yield lambda identity: self.decide_pending(identity, accept=True)

    def initialize(self) -> None:
        with self._condition:
            self._require_open()
            if self._agent is None:
                self._enable_responses_replay(self.llm)
                self._agent = self._agent_factory(
                    state=self.state,
                    llm=self.llm,
                    on_debug=lambda text: self._publish("debug", text),
                    on_tool=self._on_tool,
                    on_raw=lambda text: self._publish("raw", text),
                    on_error=lambda text: self._publish("error", text),
                )
                if isinstance(self._agent, Agent):
                    self._agent.on_context_rebased = self._record_context_rebase
                    if self._agent.agent_profile == "head":
                        self._agent.context_policy = ContextPolicy()
                        self._agent.saved_turns_provider = self._load_active_saved_turns
                        self._agent.on_session_memory_updated = self._save_active_session_memory
                        self._sync_agent_session_memory()
                self._refresh_context_telemetry()
                if getattr(self._agent, "agent_profile", "head") == "head":
                    self._agent.on_uncompacted_turn = self.head_safety.on_head_turn
                if self._store is not None:
                    self._agent.on_execution = self._on_execution
                    if isinstance(self._agent, Agent):
                        self._agent.on_context_rebuilt = self._on_context_rebuilt
                if callable(getattr(self._store, "stage_transcript", None)):
                    self._agent.on_transcript = self._on_transcript
                    self._agent.on_compaction = self._on_compaction
                if not self._restoring:
                    self._capture_context()
                    self._checkpoint()

    def attach_client(self, *, can_approve: bool = False) -> str:
        """Register a trusted adapter, not a model-selected authorization."""
        with self._condition:
            self._require_open()
            if can_approve and not self._privileged_enabled:
                raise PermissionError("Privileged operations are disabled on this host")
            identity = uuid4().hex
            self._clients[identity] = can_approve
            return identity

    def disable_privileged_operations(self) -> None:
        """Irreversible for this runtime; used for hosts without a desktop reviewer."""
        with self._condition:
            self._require_idle()
            self._privileged_enabled = False
            self._desktop_review = None
            self._desktop_client_id = None
            self._clients = dict.fromkeys(self._clients, False)
            self.state.privileged_turn.revoke()

    @property
    def providers(self):
        from llm.providers import PROVIDERS
        return PROVIDERS

    def provider_models(self, key: str) -> list[str]:
        from llm.providers import list_provider_models
        provider = self.providers.get(key)
        if provider is None:
            raise ValueError("Unknown provider")
        return list_provider_models(provider, timeout=6.0, max_retries=0)

    def list_sessions(self, limit: int = 200):
        return self.state.chat_store.list_sessions(limit=limit)

    def load_original_turns(self, session_id: str, limit: int = DEFAULT_CHAT_TURN_LIMIT):
        return self.state.chat_store.load_original_turns(session_id, limit=limit)

    def format_session_list(self, limit: int = 20) -> str:
        return self.state.chat_store.format_session_list(limit=limit)

    def detach_client(self, identity: str) -> None:
        with self._condition:
            was_approver = self._clients.pop(identity, False)
            if was_approver and not any(self._clients.values()):
                self.state.privileged_turn.revoke()
                self._publish("state_changed")

    def snapshot(self) -> RuntimeSnapshot:
        with self._condition:
            return RuntimeSnapshot(
                sequence=self._sequence,
                messages=tuple(self._messages),
                run=self._run,
                progress=self._progress,
                closed=self._closed,
                context_telemetry=self.state.context_telemetry,
                context_rebase_recent=self._context_rebase_recent,
            )

    def events_since(self, sequence: int) -> tuple[RuntimeEvent, ...]:
        with self._condition:
            if sequence < 0 or sequence > self._sequence:
                raise ValueError("Invalid runtime event cursor")
            if self._events and sequence < self._events[0].sequence - 1:
                raise EventHistoryExpired("Runtime event history expired; fetch a snapshot")
            return tuple(event for event in self._events if event.sequence > sequence)

    def submit(self, text: str) -> str:
        text = text.strip()
        if not text:
            raise ValueError("Message must not be empty")
        with self._condition:
            self._require_idle()
            self.initialize()
            # Select the session before accepting work; it cannot change mid-run.
            ensure_chat_session(self.state)
            self._run = RunInfo(run_id=uuid4().hex, user_text=text)
            self._context_rebase_recent = False
            self._progress = ""
            self._message("You", text)
            self._publish("run_started")
            self._worker = Thread(
                target=self._execute,
                args=(text, any(self._clients.values())),
                name=f"agent-run-{self._run.run_id[:12]}",
                daemon=True,
            )
            try:
                self._worker.start()
            except Exception as error:
                self._fail_run(error)
                raise
            return self._run.run_id

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: not self._is_processing(), timeout)

    def prepare_restart(self, sequence: int) -> None:
        """Atomically drain an idle host after the operator reviewed its state."""
        with self._condition:
            if self._store is not None:
                self._store.check()
            if self._is_processing() or self._approval_in_progress():
                raise RuntimeBusyError("An agent run or approval is active; finish it before restarting")
            if self._closed:
                return  # A lost drain acknowledgement is safe to retry.
            if sequence != self._sequence:
                raise ValueError("Runtime changed; review it again before restarting")
            self.close(wait=False)

    def close(self, *, wait: bool = True) -> None:
        """Stop accepting work; revoke privilege, but do not claim tool cancellation."""
        with self._condition:
            first_close = not self._closed
            self._closed = True
            self._clients.clear()
            self.state.privileged_turn.revoke()
            workers = (self._worker, self._git_worker, self._sandbox_worker, self._sandbox_apply_worker,
                       self._runtime_promote_worker)
            if first_close:
                try:
                    self._publish("state_changed")
                except PersistenceError as error:
                    # A broken disk must not prevent joining work or releasing
                    # the writer lease. No further work will be accepted.
                    self._messages.append(("Error", str(error)))
        if wait:
            try:
                for worker in workers:
                    if worker is not None and worker.ident is not None:
                        worker.join()
            finally:
                with self._condition:
                    if self._store is not None:
                        self._store.close()
                        self._store = None
                    if self.state.head_safety is self.head_safety:
                        self.state.head_safety = None
                        self.state.auto_apply_context = None
                    if self.state.on_directory_changed == self._on_directory_changed:
                        self.state.on_directory_changed = None
                self.head_safety.close()

    def new_chat(self, title: str = "") -> str:
        with self._condition:
            self._require_idle()
            self.initialize()
            # A new chat keeps the current location and the existing safety pin.
            identity = start_new_chat(self.state, title=title)
            if isinstance(self._agent, Agent):
                self._agent.session_memory = SessionMemorySnapshot()
                self._agent.last_activity_at = None
            self._reset_agent()
            self._replace_messages([])
            self._message("System", f"Started new chat session: {identity}")
            return identity

    def reset_context(self) -> None:
        with self._condition:
            self._require_idle()
            self.initialize()
            self._reset_agent()
            self._message("System", "Conversation context reset.")

    def compact_context(self) -> None:
        """Manually mask old tool I/O or summarize older turns.

        Keeps the chat and proposals. Legacy provider-side chains are left
        unchanged; compacting local Responses replay needs no API call.
        Automatic and manual compaction both update telemetry; only this
        command acknowledges the outcome in chat.
        """
        with self._condition:
            self._require_idle()
            self.initialize()
            assert self._agent is not None
            if getattr(self._agent, "has_provider_managed_context", False) is True:
                self._message(
                    "System",
                    "Context compaction skipped: provider-side chain; use \\reload_context to rebuild it.",
                )
                return
            compact = getattr(self._agent, "compact_context", None)
            result = compact(force=True) if callable(compact) else None
            if result is None:
                self._message(
                    "System",
                    "Context compaction: nothing to elide.",
                )
                return
            self._capture_context(preserve_run_id=True)
            self._message("System", f"Context compacted: ~{result.saved_tokens:,} tokens freed.")

    def reload_context(self) -> None:
        """Replay saved final turns + session memory in a fresh provider chain, not a new local chat."""
        with self._condition:
            self._require_idle()
            if not self.state.chat_session_id:
                raise ValueError("No active chat session to reload. Start or load a chat first.")
            all_turns = self.state.chat_store.load_original_turns(
                self.state.chat_session_id, limit=0,
            )
            self.initialize()
            restored_count, chapter_count = self._restore_saved_turns(all_turns, reason="manual")
            suffix = f", plus {chapter_count} continuity chapter(s)" if chapter_count else ""
            self._message(
                "System",
                f"Reloaded clean context: {restored_count} saved turns{suffix}, without tool exchanges.",
            )

    def load_chat(self, session_id: str) -> None:
        with self._condition:
            self._require_idle()
            if not any(s.session_id == session_id for s in self.state.chat_store.list_sessions(limit=0)):
                raise ValueError("Unknown chat session")
            all_turns = self.state.chat_store.load_original_turns(session_id, limit=0)
            self.initialize()
            warnings: list[str] = []
            latest = all_turns[-1].get("state", {}) if all_turns else {}
            current = self.state.model_config
            if (isinstance(latest, dict) and latest.get("provider_key") and latest.get("model")
                    and (latest["provider_key"], latest["model"]) != (current.provider_key, current.model)):
                try:
                    self.switch_model(str(latest["provider_key"]), str(latest["model"]))
                except Exception as error:  # noqa: BLE001
                    warnings.append(f"Failed to restore provider/model from chat state: {error}")
            self.state.chat_session_id = session_id
            location_notice = self._restore_location(self.state.chat_store.load_location(session_id, all_turns))
            self._restore_saved_turns(all_turns, reason="chat_load")
            for warning in warnings:
                self._message("Error", warning)
            if location_notice:
                self._message("System", location_notice)
            self._message("System", f"Loaded chat session: {session_id}")

    def switch_model(self, provider_key: str, model: str) -> None:
        from llm.providers import PROVIDERS

        with self._condition:
            self._require_idle()
            provider = PROVIDERS.get(provider_key)
            if provider is None:
                raise ValueError(f"Unknown provider: {provider_key}")
            config, llm = build_model_config_and_client(provider, model)
            self._enable_responses_replay(llm)
            self.initialize()
            assert self._agent is not None
            previous_config, previous_llm = self.state.model_config, self.llm
            self.state.model_config = config
            try:
                self._agent.set_llm(llm, system_prompt=self._system_prompt(llm))
            except Exception:
                self.state.model_config = previous_config
                self._agent.set_llm(previous_llm, system_prompt=self._system_prompt(previous_llm))
                raise
            self.llm = llm
            self._refresh_context_telemetry()
            self._capture_context()
            # A model switch must not transfer an unused next-turn privilege grant.
            self.state.privileged_turn.revoke()
            self._publish("state_changed")

    def _on_directory_changed(self) -> None:
        # The model-facing cd tool also calls this hook. Persist navigation,
        # but leave the auto-apply boundary to trusted runtime transitions.
        with self._condition:
            self._checkpoint()
            try:
                self.state.chat_store.save_location(self.state)
            except OSError as error:
                self._message("System", f"Warning: chat directory could not be saved to history: {error}")

    def change_directory(self, path: str) -> str:
        from tools.fs.read import cd

        with self._condition:
            self._require_idle()
            result = cd(self.state, path)
            role = "Error" if result.startswith("Error:") else "System"
            if role == "System":
                assert self.state.workspace_root is not None
                self.head_safety.set_repo_root(self.state.workspace_root)
            self._message(role, result)
            self._publish("state_changed")
            return result

    def set_model_setting(
        self, key: str, value: ModelSettingValue, *, client_id: str | None = None,
    ) -> None:
        with self._condition:
            self._require_open()
            revoking = key == "elevated_commands" and value is False
            if self._is_processing() and not revoking:
                raise RuntimeBusyError("Cannot change model settings while AI is processing (except revoking elevation).")
            if key == "elevated_commands" and isinstance(value, bool):
                if value:
                    if not self._privileged_enabled:
                        raise PermissionError("Privileged operations are disabled on this host")
                    self._require_approver(client_id)
                    self.state.privileged_turn.arm(ELEVATED_OPERATION)
                else:
                    self.state.privileged_turn.revoke()
            elif key == "include_diff" and (isinstance(value, bool) or value == "model"):
                self.state.model_settings.include_diff = value
            elif key == "openai_flex" and isinstance(value, bool):
                self.state.model_settings.openai_flex = value
            elif key == "openai_reasoning_effort" and (value is None or value in OPENAI_REASONING_EFFORTS):
                self.state.model_settings.openai_reasoning_effort = value
            elif key == "anthropic_reasoning_effort" and (value is None or value in ANTHROPIC_REASONING_EFFORTS):
                from typing import cast

                self.state.model_settings.anthropic_reasoning_effort = cast("AnthropicEffort | None", value)
            elif key == "gemini_thinking_level" and (value is None or value in GEMINI_THINKING_LEVELS):
                from typing import cast

                self.state.model_settings.gemini_thinking_level = cast("GeminiThinkingLevel | None", value)
            else:
                raise ValueError(f"Invalid model setting: {key}={value!r}")
            self._publish("state_changed")

    def _execute(self, text: str, approval_available: bool) -> None:
        try:
            assert self._agent is not None
            with approval_ui_context() if approval_available else nullcontext():
                reply = self._agent.step(text)
            with self._condition:
                self._refresh_context_telemetry()
                # Only finalized, coherent context may retain provider continuation.
                if not reply.startswith("Error:") and not getattr(self._agent, "_pending_native_tool_calls", None):
                    self._capture_context()
                    assert self._run is not None
                    self._context_run_id = self._run.run_id
                # Save the reply before the legacy history export. Recovery never
                # repeats the model/tool run if the JSONL export was interrupted.
                assert self._run is not None
                self._run = replace(self._run, reply=reply)
                self._checkpoint()
            try:
                self._history_recorder(self.state, text, reply)
            except Exception as error:  # noqa: BLE001
                with self._condition:
                    self._message("System", f"Warning: chat history could not be saved: {error}")
            with self._condition:
                self._message("AI", reply)
                assert self._run is not None
                self._run = replace(self._run, status="completed", reply=reply)
                self._progress = ""
                self._publish("run_finished")
        except Exception as error:  # noqa: BLE001
            with self._condition:
                self._fail_run(error)
        finally:
            with self._condition:
                self._condition.notify_all()

    def _fail_run(self, error: Exception) -> None:
        assert self._run is not None
        self._run = replace(self._run, status="failed", error=str(error))
        self._progress = ""
        self._message("Error", str(error))
        self._publish("run_finished")
        self._condition.notify_all()

    def _on_tool(self, text: str) -> None:
        review: PendingPrivilege | None = None
        with self._condition:
            self._publish("tool", text)
            if text.startswith(REQUEST_PROGRESS_PREFIX):
                self._message("System", text[len(REQUEST_PROGRESS_PREFIX):])
            elif text.startswith(PRIVILEGED_APPROVAL_PREFIX):
                identity = text[len(PRIVILEGED_APPROVAL_PREFIX):]
                if self._desktop_review is not None:
                    review = self.state.privileged_turn.pending().get(identity)
                    hint = 'Review the exact request in the Windows desktop window. '
                else:
                    hint = 'Open \\pending (or F9) to review and accept or reject. '
                self._message(
                    'Approval', f'Administrator approval required — request #{identity}. '
                    f'{hint}Nothing has executed.',
                )
                self._publish("approval_required", identity)
            elif text.startswith(PRIVILEGED_EVIDENCE_PREFIX):
                if not self._progress:
                    self._message(
                        "System", "Privileged request progress appears above the chat. "
                        "Progress is not proof of execution, completion, or cleanup.",
                    )
                self._progress = text[len(PRIVILEGED_EVIDENCE_PREFIX):]
                self._publish("progress", self._progress)
        if review is not None:
            self._review_on_desktop(review)

    def _review_on_desktop(self, review: PendingPrivilege) -> None:
        from adapters.textual.approval_review import render_privileged_review

        reviewer = self._desktop_review
        if reviewer is None:
            return
        gate = self.state.privileged_turn
        accepted = False
        if review.claim.operation == ELEVATED_OPERATION:
            display = render_privileged_review(
                review, decision_hint='Accepting the exact request here asks Windows for UAC. Reject or close to decline.',
            ).plain
            try:
                accepted = reviewer.ask(display, review.review_sha256, lambda: gate.execution_cancelled(review.claim))
            except Exception:  # noqa: BLE001
                accepted = False  # Crash or invalid review transport is never approval.
        with self._condition:
            if gate.pending().get(review.id) == review:
                self.decide_pending(review.id, accept=accepted, client_id=self._desktop_client_id)

    def _publish(
        self, kind: str, text: str = "", *, role: str = "",
        messages: tuple[tuple[str, str], ...] = (),
    ) -> None:
        with self._condition:
            self._sequence += 1
            self._events.append(RuntimeEvent(
                sequence=self._sequence, kind=kind, text=text, role=role,
                run_id=self._run.run_id if self._run is not None else None,
                messages=messages,
            ))
            self._checkpoint()

    def _message(self, role: str, text: str) -> None:
        if role == "AI" and is_internal_tool_artifact(text):
            return
        self._messages.append((role, text))
        self._publish("message", text, role=role)

    def _replace_messages(self, messages: list[tuple[str, str]]) -> None:
        self._messages = messages
        self._run = None
        self._progress = ""
        self._publish("conversation_changed", messages=tuple(messages))

    def _is_processing(self) -> bool:
        return self._run is not None and self._run.status == "running"

    def _require_open(self) -> None:
        if self._store is not None:
            self._store.check()
        if self._closed:
            raise RuntimeError("Agent runtime is closed")

    def _require_idle(self) -> None:
        self._require_open()
        if self._is_processing():
            raise RuntimeBusyError("Another agent run is already active")

    def _system_prompt(self, llm: LLMClient) -> str:
        assert self._agent is not None
        return build_system_prompt(
            self.state,
            include_runtime_snapshot=getattr(llm, "local_replay_configured", False) is not True,
            use_native_tools=getattr(llm, "supports_native_tools", False),
            tool_registry=self._agent.registry,
        )

    def _refresh_context_telemetry(self) -> None:
        """Refresh under the runtime lock; publish alongside the next runtime event."""
        assert self._agent is not None
        try:
            compose = getattr(self._agent, "context_composition", None)
            composition = compose() if callable(compose) else ContextComposition(
                estimated_total_tokens=estimate_tokens(self._agent.messages),
            )
            self.state.context_telemetry = build_context_telemetry(
                composition, previous=self.state.context_telemetry,
                memory=getattr(self._agent, "session_memory", None),
            )
        except Exception as error:  # noqa: BLE001 - diagnostics must not fail a turn or change chat.
            _LOGGER.warning("Context telemetry refresh failed (%s)", type(error).__name__)

    def _record_context_rebase(self, reason: RebaseReason, saved_tokens: int) -> None:
        with self._condition:
            self._refresh_context_telemetry()
            self.state.context_telemetry = replace(
                self.state.context_telemetry,
                last_rebase_reason=reason,
                last_rebase_saved_tokens=max(0, saved_tokens),
                last_rebase_at=datetime.now(UTC).isoformat(),
            )
            self._context_rebase_recent = reason not in {"manual", "chat_load"} and saved_tokens > 0

    def _load_active_saved_turns(self) -> list[dict]:
        session_id = self.state.chat_session_id
        if not session_id:
            return []
        return self.state.chat_store.load_original_turns(session_id, limit=0)

    def _save_active_session_memory(self, snapshot: SessionMemorySnapshot) -> None:
        session_id = self.state.chat_session_id
        if not session_id:
            return
        self.state.chat_store.save_session_memory(session_id, snapshot)

    def _sync_agent_session_memory(self) -> None:
        if not isinstance(self._agent, Agent):
            return
        session_id = self.state.chat_session_id
        if not session_id:
            self._agent.session_memory = SessionMemorySnapshot()
            self._agent.last_activity_at = None
            return
        self._agent.session_memory = self.state.chat_store.load_session_memory(session_id)
        self._agent.last_activity_at = self.state.chat_store.latest_turn_timestamp(session_id)

    def _restore_saved_turns(self, all_turns: list[dict], *, reason: RebaseReason) -> tuple[int, int]:
        assert self._agent is not None
        before = estimate_tokens(self._agent.messages) if reason == "manual" else 0
        policy = getattr(self._agent, "context_policy", None) or ContextPolicy()
        session_id = self.state.chat_session_id
        memory = (
            self.state.chat_store.load_session_memory(session_id)
            if session_id
            else SessionMemorySnapshot()
        )
        split_point = select_dialogue_split(all_turns, policy)
        if split_point > 0 and getattr(self._agent, "context_policy", None) is not None:
            # Deterministic consolidation keeps \reload_context and \history fast and $0.
            updated_memory = consolidate_session_memory(
                memory, all_turns, split_point, summarize_fn=None, policy=policy,
            )
            if updated_memory != memory:
                memory = updated_memory
                if session_id:
                    self.state.chat_store.save_session_memory(session_id, memory)

        visible_turns = all_turns[split_point:]
        messages: list[tuple[str, str]] = []
        for turn in visible_turns:
            messages.extend((
                ("You", str(turn.get("user", ""))),
                ("AI", str(turn.get("assistant_final", ""))),
            ))
        # Agent.reset also clears stateful provider continuation IDs. Do not
        # carry an old response chain (and its hidden tool context) into replay.
        self._reset_agent()
        assert self._agent is not None
        if isinstance(self._agent, Agent):
            self._agent.session_memory = memory
            self._agent.last_activity_at = (
                self.state.chat_store.latest_turn_timestamp(session_id) if session_id else None
            )
        rebuilt = build_rebased_context(
            all_turns,
            memory,
            policy,
            decision=RebaseDecision("rebase_clean", reason, ContextComposition()),
            system_messages=self._agent.messages[:1],
        )
        self._agent.messages[:] = rebuilt
        saved = before - estimate_tokens(self._agent.messages) if reason == "manual" else 0
        self._record_context_rebase(reason, saved)
        self._capture_context()
        self._replace_messages(messages)
        return len(visible_turns), len(memory.chapters)

    def _reset_agent(self) -> None:
        assert self._agent is not None
        self._agent.reset(self._system_prompt(self.llm))
        self.state.context_telemetry = ContextTelemetrySnapshot()
        self._context_rebase_recent = False
        self._refresh_context_telemetry()
        self._capture_context()

    def _restore_location(self, saved: dict, *, rebind_safety: bool = True) -> str | None:
        requested_cwd = saved_path(saved.get("cwd")) or self._startup_cwd
        requested_root = saved_path(saved.get("workspace_root"))
        startup_root = existing_directory(self._startup_workspace)
        boundary = requested_root or self._startup_workspace
        workspace = existing_workspace = existing_directory(boundary)
        cwd = existing_directory(requested_cwd)
        notices = []
        if cwd is None:
            # Prefer the nearest surviving parent inside the workspace. If
            # the workspace is gone too, don't land in an unrelated ancestor.
            if workspace is not None and requested_cwd.is_relative_to(boundary):
                for parent in requested_cwd.parents:
                    if not parent.is_relative_to(boundary):
                        break
                    cwd = existing_directory(parent)
                    if cwd is not None:
                        break
            cwd = (cwd or workspace or existing_directory(self._startup_cwd)
                   or existing_directory(self.state.installation_root) or Path(self._startup_cwd.anchor))
            notices.append(f"Current directory was removed or unavailable. Using: {cwd}")
        if requested_root is None or workspace is None or not cwd.is_relative_to(workspace):
            workspace = workspace_for(cwd, startup_root)
        if requested_root is not None and existing_workspace != workspace:
            notices.append(f"Saved workspace is unavailable or no longer contains the directory. Using: {workspace}")
        self.state.cwd, self.state.workspace_root = cwd, workspace
        if rebind_safety:
            self.head_safety.set_repo_root(workspace)
        return " ".join(notices) or None

    def _ensure_existing_cwd(self) -> str | None:
        # This also runs after auto-approval. Repair a trusted location when
        # idle, but never adopt a workspace chosen by the model's cd tool.
        workspace = self.state.workspace_root
        notice = self._restore_location(
            {"cwd": str(self.state.cwd), "workspace_root": str(workspace)},
            rebind_safety=not self._is_processing() and workspace == self.head_safety.repo_root,
        )
        if notice:
            self._on_directory_changed()
        return notice

    def pending(self) -> dict[int | str, PendingEdit | PendingPrivilege]:
        return _service_pending.pending(self)

    def decide_pending(
        self, identity: int | str, *, accept: bool, client_id: str | None = None,
    ) -> str:
        return _service_pending.decide_pending(self, identity, accept=accept, client_id=client_id)

    def decide_file_pending(self, identity: int, *, accept: bool, revision: str) -> str:
        return _service_pending.decide_file_pending(self, identity, accept=accept, revision=revision)

    # Bind the worker and persistence callbacks to the existing runtime state.
    _start_git_approval = _service_pending._start_git_approval
    _execute_git_approval = _service_pending._execute_git_approval
    _approval_in_progress = _service_pending._approval_in_progress
    _start_sandbox_job_approval = _service_pending._start_sandbox_job_approval
    _execute_sandbox_job_approval = _service_pending._execute_sandbox_job_approval
    _start_sandbox_apply_approval = _service_pending._start_sandbox_apply_approval
    _execute_sandbox_apply_approval = _service_pending._execute_sandbox_apply_approval
    _require_approver = _service_pending._require_approver

    _enable_responses_replay = _service_persistence._enable_responses_replay
    _on_execution = _service_persistence._on_execution
    _on_transcript = _service_persistence._on_transcript
    _on_compaction = _service_persistence._on_compaction
    _on_context_rebuilt = _service_persistence._on_context_rebuilt
    _capture_context = _service_persistence._capture_context
    _checkpoint = _service_persistence._checkpoint
    _recover = _service_persistence._recover
