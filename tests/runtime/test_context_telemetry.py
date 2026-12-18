"""Quiet context telemetry from provider request through the wire."""
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.agent import Agent
from core.context_harness import (
    ContextComposition,
    ContextTelemetrySnapshot,
    ContinuityChapter,
    SessionMemorySnapshot,
    WorkingState,
)
from core.context_telemetry import build_context_telemetry, input_token_counts
from core.tool_registry import ToolRegistry
from runtime.events import RuntimeSnapshot
from runtime.remote import RemoteRuntimeClient
from runtime.server import create_server
from runtime.service import AgentRuntime
from runtime.wire import decode_snapshot
from tests.runtime_helpers import make_runtime

TELEMETRY = ContextTelemetrySnapshot(
    tokens=18_000, tokens_source="measured", reclaimable_tokens=5_000,
    cached_tokens=14_760, uncached_tokens=3_240, cache_hit_pct=82,
    chapter_count=2, has_working_state=True, last_rebase_reason="warm_reclaim",
    last_rebase_saved_tokens=54_000, last_rebase_at="2026-01-02T03:04:05+00:00",
)


def test_telemetry_snapshot_round_trip_and_legacy_omission():
    assert ContextTelemetrySnapshot.from_dict(TELEMETRY.to_dict()) == TELEMETRY
    snapshot = RuntimeSnapshot(3, (("You", "hi"),), None, "", False, TELEMETRY, True)
    wire = asdict(snapshot)
    assert decode_snapshot(wire) == snapshot
    del wire["context_telemetry"], wire["context_rebase_recent"]
    assert decode_snapshot(wire) == RuntimeSnapshot(3, (("You", "hi"),), None, "", False)


@pytest.mark.parametrize(("usage", "expected"), [
    (SimpleNamespace(prompt_tokens=1000, prompt_tokens_details=SimpleNamespace(cached_tokens=820)),
     (1000, "measured", 820, 180, 82)),
    ({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 0}},
     (1000, "measured", 0, 1000, 0)),
    ({"input_tokens": 100, "cache_creation_input_tokens": 80, "cache_read_input_tokens": 820},
     (1000, "measured", 820, 180, 82)),
    (SimpleNamespace(prompt_token_count=1000, cached_content_token_count=780, candidates_token_count=333),
     (1000, "measured", 780, 220, 78)),
    ({"input_tokens": 1000, "uncached_input_tokens": 50}, (1000, "measured", 950, 50, 95)),
    ({"prompt_tokens": 1000}, (1000, "measured", None, None, None)),
    ({"prompt_tokens": 1000, "cached_input_tokens": 1001}, (1000, "measured", None, None, None)),
    ({"prompt_tokens": 0, "cached_input_tokens": 0}, (2000, "estimated", None, None, None)),
    ({"output_tokens": 10}, (2000, "estimated", None, None, None)),
    (None, (2000, "estimated", None, None, None)),
])
def test_projection_uses_measured_total_or_falls_back_without_stale_cache(usage, expected):
    total, cached, uncached = input_token_counts(usage)
    telemetry = build_context_telemetry(ContextComposition(
        estimated_total_tokens=2000, reclaimable_tokens=150,
        measured_input_tokens=total, measured_cached_tokens=cached, measured_uncached_tokens=uncached,
    ), previous=TELEMETRY)
    assert (
        telemetry.tokens, telemetry.tokens_source, telemetry.cached_tokens,
        telemetry.uncached_tokens, telemetry.cache_hit_pct,
    ) == expected
    assert telemetry.reclaimable_tokens == 150
    assert telemetry.last_rebase_at == TELEMETRY.last_rebase_at
    assert telemetry.chapter_count == TELEMETRY.chapter_count


def test_measured_runtime_updates_and_missing_usage_falls_back(tmp_path):
    fixture, _ = make_runtime(tmp_path)
    state = fixture.state
    fixture.close()
    llm = SimpleNamespace(supports_native_tools=False)
    usage_samples = iter([{"prompt_tokens": 18_000, "cached_input_tokens": 14_760}, None])

    def chat(*args, **kwargs):
        llm.last_usage = next(usage_samples)
        return "done"

    llm.chat = chat
    runtime = AgentRuntime(
        state=state, llm=llm,
        agent_factory=lambda **kwargs: Agent("fixture system", tool_registry=ToolRegistry(), **kwargs),
    )
    try:
        runtime.initialize()
        runtime._agent.session_memory = SessionMemorySnapshot(
            working_state=WorkingState(objective="fixture objective"),
            chapters=(ContinuityChapter(1, 1, 3, "Fixture chapter"),),
            total_archived_chapters=5,
        )
        runtime.submit("first")
        assert runtime.wait_for_idle(5)
        first = runtime.snapshot()
        assert first.messages == (("You", "first"), ("AI", "done"))
        measured = first.context_telemetry
        assert measured == state.context_telemetry
        assert (measured.tokens, measured.tokens_source, measured.cache_hit_pct) == (18_000, "measured", 82)
        assert measured.chapter_count == 1 and measured.has_working_state

        runtime.submit("no usage reported")
        assert runtime.wait_for_idle(5)
        estimated = runtime.snapshot().context_telemetry
        assert estimated.tokens > 0 and estimated.tokens_source == "estimated"
        assert estimated.cache_hit_pct is estimated.cached_tokens is estimated.uncached_tokens is None
    finally:
        runtime.close()


def test_telemetry_refresh_failure_does_not_affect_chat(tmp_path, caplog):
    runtime, agent = make_runtime(tmp_path)

    def fail():
        raise ValueError("sensitive payload")

    agent.context_composition = fail
    try:
        runtime.submit("normal turn")
        assert runtime.wait_for_idle(5)
        assert runtime.snapshot().messages == (("You", "normal turn"), ("AI", "answer: normal turn"))
        assert "Context telemetry refresh failed (ValueError)" in caplog.text
        assert "sensitive payload" not in caplog.text
    finally:
        runtime.close()


def test_server_snapshot_and_websocket_ingest_into_remote_client(tmp_path):
    runtime, _ = make_runtime(tmp_path)
    token = "offline-token-" + "x" * 32
    url = "http://127.0.0.1"
    remote = RemoteRuntimeClient(url, token)
    app = create_server(runtime, token=token)
    runtime.state.context_telemetry = TELEMETRY
    with TestClient(app, base_url=url, headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.get("/v1/snapshot")
        assert response.status_code == 200
        frame = response.json()
        assert frame["snapshot"]["context_telemetry"] == TELEMETRY.to_dict()
        remote._ingest(frame)
        assert remote.snapshot().context_telemetry == remote.state.context_telemetry == TELEMETRY

        with client.websocket_connect("ws://127.0.0.1/v1/events") as websocket:
            start = websocket.receive_json()
            cursor = remote.snapshot().sequence
            # A purely observational update must reach the client even when
            # the conversation cursor (and chat transcript) hasn't changed.
            updated = replace(TELEMETRY, tokens=20_000, cached_tokens=15_000, uncached_tokens=5_000, cache_hit_pct=75)
            with runtime._condition:
                runtime.state.context_telemetry = updated
                runtime._context_rebase_recent = True
            next_frame = websocket.receive_json()
            assert not next_frame["reset"] and next_frame["events"] == []
            assert next_frame["snapshot"]["sequence"] == start["snapshot"]["sequence"]
            remote._ingest(next_frame)
            assert remote.snapshot().context_telemetry == updated
            assert remote.snapshot().context_rebase_recent
            assert remote.snapshot().messages == ()
            assert all(event.kind != "message" for event in remote.events_since(cursor))

        # An older server frame with no context fields is still accepted.
        del frame["snapshot"]["context_telemetry"], frame["snapshot"]["context_rebase_recent"]
        remote._ingest(frame)
        assert remote.snapshot().context_telemetry == remote.state.context_telemetry == ContextTelemetrySnapshot()
        assert not remote.snapshot().context_rebase_recent
