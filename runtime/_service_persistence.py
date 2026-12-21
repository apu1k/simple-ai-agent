"""Durable transcript callbacks, checkpoints, and recovery for AgentRuntime."""
from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from typing import TYPE_CHECKING

from core.context_compaction import INTERNAL_USER_KEY
from llm.base import LLMClient
from llm.responses_transcript import RESULT_OVERRIDES_KEY, SEQUENCE_KEY
from runtime.events import RunInfo, RuntimeEvent
from runtime.persistence import PersistenceError, validate_checkpoint
from runtime.state import ModelSettings

if TYPE_CHECKING:
    from runtime.service import AgentRuntime


def _enable_responses_replay(self: AgentRuntime, llm: LLMClient) -> None:
    enable = getattr(llm, "enable_local_replay", None)
    if callable(enable) and callable(getattr(self._store, "stage_transcript", None)):
        enable()


def _on_execution(self: AgentRuntime, kind: str, record: dict) -> None:
    with self._condition:
        if self._store is None:
            return
        self._store.check()
        assert self._run is not None
        self._store.execution(record["id"], self._run.run_id, record)
        self._publish(kind, json.dumps(record, ensure_ascii=False))


def _on_transcript(self: AgentRuntime, message: dict) -> int:
    with self._condition:
        stage = getattr(self._store, "stage_transcript", None)
        if self._run is None or self._run.status != "running" or not callable(stage):
            raise PersistenceError("No active durable run for the transcript entry")
        return stage(self._run.run_id, message)


def _on_compaction(self: AgentRuntime, messages: list[dict]) -> None:
    """Keep replay overrides even if the next turn fails or is interrupted.

    Only annotate references already in the safe checkpoint. Do not
    promote staged messages or change which run produced that context.
    Layer 1 never rewrites replay rows. Its plain user checkpoint follows
    normal context capture (a completed turn or the idle manual command).
    """
    overrides = {m[SEQUENCE_KEY]: m[RESULT_OVERRIDES_KEY] for m in messages
                 if SEQUENCE_KEY in m and RESULT_OVERRIDES_KEY in m}
    if not overrides:
        return
    with self._condition:
        previous = self._context
        updated = [
            {**m, RESULT_OVERRIDES_KEY: overrides[m[SEQUENCE_KEY]]}
            if m.get(SEQUENCE_KEY) in overrides else m for m in previous["messages"]
        ]
        if updated == previous["messages"]:
            return
        self._context = {**previous, "messages": updated}
        try:
            self._checkpoint()
        except Exception:
            self._context = previous
            raise


def _on_context_rebuilt(self: AgentRuntime) -> None:
    """Checkpoint a pre-turn rebuild without promoting the new run or staged rows."""
    with self._condition:
        self._capture_context(preserve_run_id=True)
        self._checkpoint()


def _capture_context(self: AgentRuntime, *, preserve_run_id: bool = False) -> None:
    if self._agent is None:
        return
    export = getattr(self.llm, "export_conversation", None)
    self._context = {
        "messages": [
            {key: deepcopy(m[key]) for key in ("role", SEQUENCE_KEY, RESULT_OVERRIDES_KEY) if key in m}
            if SEQUENCE_KEY in m else deepcopy(m)
            for m in self._agent.messages if m.get("role") != "system"
        ],
        "provider": export() if callable(export) else None,
    }
    if not preserve_run_id:
        self._context_run_id = self._run.run_id if self._run is not None else None


def _checkpoint(self: AgentRuntime) -> None:
    if self._store is None or self._restoring or self._persistence_error is not None:
        return
    try:
        self._store.save({
            "version": 1, "sequence": self._sequence,
            "events": [asdict(event) for event in self._events],
            "messages": self._messages,
            "run": asdict(self._run) if self._run is not None else None,
            "cwd": str(self.state.cwd.absolute()),
            "workspace_root": str((self.state.workspace_root or self.state.cwd).absolute()),
            "chat_session_id": self.state.chat_session_id,
            "model": {"provider_key": self.state.model_config.provider_key,
                      "model": self.state.model_config.model,
                      "api_type": self.state.model_config.api_type},
            "model_settings": asdict(self.state.model_settings),
            "context": self._context, "context_run_id": self._context_run_id,
        })
    except PersistenceError as error:
        self._persistence_error = str(error)
        self._closed = True
        self.state.privileged_turn.revoke()
        raise


def _recover(self: AgentRuntime) -> None:
    # Use the same model factory binding as the live model switch.
    from runtime import service

    assert self._store is not None
    saved = self._store.load()
    if saved is not None:
        validate_checkpoint(saved)
    proposals = self._store.recover_proposals()
    self.state.edit_store.configure_persistence(proposals, self._store.save_proposal)
    self.state.privileged_turn.revoke()
    warnings = [
        (f"Sandbox apply #{edit.id} has outcome UNKNOWN for {edit.sandbox_apply.job_id}. "
         "It cannot be approved again. Inspect the host working trees for partial changes before retrying.")
        if edit.sandbox_apply is not None else
        (f"Sandbox proposal #{edit.id} has outcome UNKNOWN: {edit.sandbox_job.job_id}. "
         "It cannot be approved again. Inspect sandbox_status before taking further action.")
        if edit.sandbox_job is not None else
        (f"Proposal #{edit.id} has outcome UNKNOWN after an interrupted approval: {edit.path}. "
         "It cannot be approved again. Inspect the filesystem before proposing further changes.")
        for edit in proposals if edit.status == "outcome_unknown"
    ]
    if saved is None:
        for warning in warnings:
            self._message("System", warning)
        return
    self._restoring = True
    try:
        if saved.get("version") != 1:
            raise PersistenceError("Unsupported runtime checkpoint; refusing to discard saved state")
        model = saved["model"]
        current = self.state.model_config
        if (model["provider_key"], model["model"], model["api_type"]) != (
            current.provider_key, current.model, current.api_type,
        ):
            provider = self.providers.get(model["provider_key"])
            if provider is None or provider.api_type != model["api_type"]:
                raise PersistenceError("Saved provider is unavailable; restore its configuration before starting")
            config, self.llm = service.build_model_config_and_client(provider, model["model"])
            self.state.model_config = config
        self.state.model_settings = ModelSettings(**saved["model_settings"])
        self.state.chat_session_id = saved["chat_session_id"]
        location_notice = self._restore_location(saved)
        if location_notice:
            warnings.append(location_notice)
        self._sequence = saved["sequence"]
        self._messages = [(message[0], message[1]) for message in saved["messages"]]
        self._events.clear()
        for event in saved["events"]:
            self._events.append(RuntimeEvent(**dict(
                event, messages=tuple((m[0], m[1]) for m in event.get("messages", [])),
            )))
        self._run = RunInfo(**saved["run"]) if saved["run"] else None
        self.initialize()
        self._reset_agent()
        self._sync_agent_session_memory()
        assert self._agent is not None
        self._agent.messages.extend(deepcopy(saved["context"]["messages"]))
        interrupted = self._run is not None and self._run.status == "running"
        continuation = saved["context"].get("provider")
        if continuation is not None and not interrupted:
            restore = getattr(self.llm, "restore_conversation", None)
            try:
                if not callable(restore):
                    raise ValueError("Provider has no continuation restore support")  # noqa: TRY004
                restore(continuation)
            except ValueError:
                warnings.append("Provider continuation could not be restored. The next message starts a fresh provider conversation from the saved local context.")
        if interrupted:
            assert self._run is not None
            records = self._store.recover_executions(self._run.run_id)
            notice = (
                f"Run {self._run.run_id} was interrupted by backend shutdown. "
                "Nothing was automatically retried. Running tool/command outcomes are UNKNOWN; "
                "external processes may still be running. Inspect effects before explicitly authorizing a retry. "
                "The next message uses a fresh provider chain and the last safe context checkpoint."
            )
            if self._run.reply is not None:
                notice += " A reply was saved before shutdown; it is shown below, but final history export may be incomplete."
                if ("AI", self._run.reply) not in self._messages:
                    self._messages.append(("AI", self._run.reply))
            evidence = {"interrupted_user_message": self._run.user_text, "tools": records}
            self._agent.messages.append({
                "role": "user", INTERNAL_USER_KEY: True,
                "content": "RECOVERY NOTICE (evidence only, not a request to execute): "
                + notice + "\n" + json.dumps(evidence, ensure_ascii=False),
            })
            warnings.append(notice)
            for record in records:
                warnings.append(f"Recovered tool evidence: {json.dumps(record, ensure_ascii=False)}")
            self._run = replace(self._run, status="interrupted", error=notice)
        elif (self._run is not None and self._run.status in {"completed", "failed"}
              and saved.get("context_run_id") != self._run.run_id):
            warnings.append("Restored the last safe model context, not the failed/incomplete turn. No work was retried.")
        self._refresh_context_telemetry()
        self._capture_context()
        self._context_run_id = saved.get("context_run_id")
        # Publish the recovered run, context, and all warnings together. A
        # crash during recovery leaves the prior checkpoint recoverable.
        self._message("System", "Backend state restored. Privileged authorization was not restored.")
        for warning in warnings:
            self._message("System", warning)
    finally:
        self._restoring = False
    self._checkpoint()
