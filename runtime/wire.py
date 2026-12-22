"""Explicit, credential-free per-conversation wire views."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

from core.context_harness import ContextTelemetrySnapshot
from editing.model import EditKind
from runtime.events import RunInfo, RuntimeEvent, RuntimeSnapshot
from runtime.sandbox_rail import list_sandbox_workers

API_VERSION = 1


def proposal_revision(edit: Any, session_id: str | None = None) -> str:
    encoded = json.dumps([session_id, asdict(edit)], default=str, sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PendingView:
    id: int
    path: str
    kind: EditKind
    status: str
    diff: str
    revision: str


def public_providers(runtime: Any) -> dict[str, dict[str, Any]]:
    return {
        key: {"key": key, "label": p.label, "default_model": p.default_model,
              "supports_model_listing": p.supports_model_listing}
        for key, p in runtime.providers.items()
    }


def public_frame(runtime: Any, server_id: str, cursor: int | None = None) -> dict[str, Any]:
    # Snapshot, display state, pending revisions, and replay cursor are atomic
    # with respect to runtime commands. Never serialize AgentState/ModelConfig.
    from runtime.events import EventHistoryExpired
    with runtime._condition:
        snapshot = runtime.snapshot()
        reset = cursor is None
        events: tuple[RuntimeEvent, ...] = ()
        if not reset:
            try:
                events = runtime.events_since(cursor)
            except (EventHistoryExpired, ValueError):
                reset = True
        state = runtime.state
        model = state.model_config
        pending = [
            asdict(PendingView(
                id=edit.id, path=str(edit.path), kind=edit.kind, status=edit.status,
                diff=edit.diff, revision=proposal_revision(edit, state.chat_session_id),
            ))
            for edit in runtime.pending().values() if isinstance(edit.id, int)
        ]
        sandbox_workers = list_sandbox_workers(state.edit_store)
        return {
            "sandbox_workers": sandbox_workers,
            "version": API_VERSION, "server_id": server_id, "reset": reset,
            "snapshot": asdict(snapshot),
            "events": [asdict(event) for event in events],
            "state": {
                # The event stream compares display state to decide when to push.
                # Queue changes do not advance the conversation event cursor.
                "sandbox_rail_revision": sha256(json.dumps(sandbox_workers, sort_keys=True).encode()).hexdigest(),
                "cwd": str(state.cwd), "chat_session_id": state.chat_session_id,
                "model_config": {"provider_key": model.provider_key,
                                 "provider_label": model.provider_label,
                                 "model": model.model, "api_type": model.api_type},
                "model_settings": asdict(state.model_settings),
                "desktop_elevation": (
                    {"status": state.privileged_turn.status, "armed_operation": state.privileged_turn.armed_operation}
                    if runtime.desktop_approval_enabled else None
                ),
            },
            "pending": pending,
        }


def display_state(
    data: dict[str, Any] | None = None, *, context_telemetry: ContextTelemetrySnapshot | None = None,
) -> SimpleNamespace:
    from runtime.state import ModelSettings

    data = data or {
        "cwd": "Connecting to agent server…", "chat_session_id": None,
        "model_config": {"provider_key": "", "provider_label": "Disconnected",
                         "model": "", "api_type": ""},
        "model_settings": {},
    }
    desktop = data.get('desktop_elevation')
    return SimpleNamespace(
        desktop_approval_enabled=isinstance(desktop, dict),
        context_telemetry=context_telemetry if context_telemetry is not None else ContextTelemetrySnapshot(),
        cwd=data["cwd"], chat_session_id=data["chat_session_id"],
        model_config=SimpleNamespace(**data["model_config"]),
        model_settings=SimpleNamespace(**{**asdict(ModelSettings()), **data["model_settings"]}),
        privileged_turn=SimpleNamespace(
            **(desktop if isinstance(desktop, dict) else {'status': 'disabled (no desktop approval)', 'armed_operation': None}),
        ),
    )


def decode_snapshot(data: dict[str, Any]) -> RuntimeSnapshot:
    return RuntimeSnapshot(
        sequence=data["sequence"], messages=tuple(tuple(m) for m in data["messages"]),
        run=RunInfo(**data["run"]) if data["run"] else None,
        progress=data["progress"], closed=data["closed"],
        context_telemetry=ContextTelemetrySnapshot.from_dict(data.get("context_telemetry")),
        context_rebase_recent=data.get("context_rebase_recent") is True,
    )
