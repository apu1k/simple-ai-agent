"""Exercise the Head agent's context harness through real offline runtime turns."""

from __future__ import annotations

import json
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from anthropic.types import Message
from fastapi.testclient import TestClient

from adapters.textual.commands import _handle_command
from core.agent import Agent
from core.context_harness import SessionMemorySnapshot
from core.context_rebase import has_unresolved_tool_exchange
from core.tool_registry import ToolRegistry, ToolSpec
from llm.anthropic_messages import AnthropicMessagesClient
from llm.base import LLMResponse, NativeToolCall
from llm.openai_chat import OpenAIChatClient
from llm.openai_responses import OpenAIResponsesClient
from llm.providers import ProviderConfig
from runtime.chat_store import ChatStore
from runtime.remote import RemoteRuntimeClient
from runtime.server import create_server
from runtime.service import AgentRuntime
from runtime.state import AgentState, ModelConfig

_SYSTEM = "Static safety instruction: never change files."
_TOOL = "big_read"
_PAYLOAD = "DEAD_TOOL_PAYLOAD:"
_WORKING = "[WORKING STATE"
_CONTINUITY = "[CONTINUITY"


class _Clock:
    now = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


class _ScriptedHeadLLM:
    def __init__(self, *replies, native=False, summary_error=None):
        self.replies = iter(replies)
        self.supports_native_tools = native
        self.summary_error = summary_error
        self.calls = []
        self.summaries = []
        self.resets = 0
        self.last_usage = None

    def reset_conversation(self):
        self.resets += 1

    def chat(self, messages, *, tools=None, tool_choice=None):
        if len(messages) == 1 and messages[0]["content"].startswith("Consolidate session memory."):
            self.summaries.append(deepcopy(messages))
            if self.summary_error is not None:
                raise self.summary_error
            return ""  # Exercise the deterministic consolidation path by default.
        self.calls.append(deepcopy(messages))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def make_runtime(tmp_path, monkeypatch):
    # The safety observer is real, but never make a watcher API call in these tests.
    monkeypatch.setattr("runtime.head_safety.HeadSafetyController.on_head_turn", lambda *_: None)
    # Use the same static prompt at construction, reload and checkpoint recovery.
    monkeypatch.setattr("runtime.service.build_system_prompt", lambda *_args, **_kwargs: _SYSTEM)
    with ExitStack() as stack:
        def make(llm, *, size=24_000, model="offline-head", context_window=None, durable=False):
            registry = ToolRegistry()
            registry.register(ToolSpec(_TOOL, lambda key="one": f"{_PAYLOAD}{key}:" + "X" * size,
                                       "Return a deterministic read observation.", {"key": "Evidence key"}))
            config = ModelConfig("fixture", "Offline", model, None, None,
                                 getattr(llm, "api_type", "chat_completions"), context_window=context_window)
            state = AgentState(tmp_path, config, chat_store=ChatStore(tmp_path / "history"))
            runtime = AgentRuntime(
                state=state, llm=llm, persistence_path=tmp_path / "runtime.sqlite3" if durable else None,
                agent_factory=lambda **kwargs: Agent(_SYSTEM, tool_registry=registry, **kwargs),
            )
            stack.callback(runtime.close)
            runtime.initialize()
            return runtime

        yield make


def _read(key="one"):
    return json.dumps({"action": _TOOL, "input": {"key": key}})


def _native_read(key):
    signature = {"google": {"thought_signature": f"signature-{key}"}}
    return LLMResponse(None, [NativeToolCall(f"call-{key}", _TOOL, {"key": key}, signature)])


def _finish(runtime, text, reply):
    runtime.submit(text)
    assert runtime.wait_for_idle(5)
    run = runtime.snapshot().run
    assert run.status == "completed"
    assert run.reply == reply


def _assert_silent_turn(runtime, before, user, reply):
    assert runtime.snapshot().messages == (*before.messages, ("You", user), ("AI", reply))
    events = runtime.events_since(before.sequence)
    assert not any(event.kind in {"conversation_changed", "error"} for event in events)


def _assert_no_tool_io(messages):
    dump = json.dumps(messages)
    for dead in (_TOOL, _PAYLOAD, "TOOL RESULT", "[elided", "function_call", "tool_calls", "thought_signature"):
        assert dead not in dump


@pytest.mark.parametrize("summary_error", [None, RuntimeError("summarizer unavailable")], ids=["idle", "fallback"])
def test_cold_cache_rebase_is_silent_and_preserves_constraints(make_runtime, summary_error):
    clock = _Clock()
    llm = _ScriptedHeadLLM(_read(), "Read complete.", "Warm reply.", "Still respecting the constraint.",
                           summary_error=summary_error)
    runtime = make_runtime(llm)
    agent = runtime._agent
    agent._clock = clock
    constraint = "Constraint: never touch legacy.py."
    _finish(runtime, constraint, "Read complete.")
    assert agent.context_composition().reclaimable_tokens >= 4_000
    assert _PAYLOAD in str(llm.calls[-1])

    clock.advance(minutes=19, seconds=59)
    _finish(runtime, "Almost cold", "Warm reply.")
    assert llm.resets == 0
    assert _PAYLOAD in str(llm.calls[-1])
    assert llm.summaries == []

    before = runtime.snapshot()
    clock.advance(minutes=20)
    _finish(runtime, "What constraint are we keeping?", "Still respecting the constraint.")
    after = runtime.snapshot()
    morning = llm.calls[-1]
    _assert_no_tool_io(morning)
    assert morning[0] == llm.calls[0][0]
    assert morning[0]["role"] == "system" and morning[0]["content"].startswith(_SYSTEM)
    assert any(_WORKING in m["content"] and "never touch legacy.py" in m["content"] for m in morning[1:])
    assert len(llm.summaries) == 1 and _PAYLOAD not in repr(llm.summaries)
    assert "summarizer unavailable" not in repr(after.messages)
    assert llm.resets == 1
    _assert_silent_turn(runtime, before, "What constraint are we keeping?", "Still respecting the constraint.")
    assert after.context_rebase_recent
    assert after.context_telemetry.last_rebase_reason == "idle"
    assert after.context_telemetry.last_rebase_saved_tokens >= 4_000
    assert after.context_telemetry.has_working_state
    saved = runtime.state.chat_store.load_session_memory(runtime.state.chat_session_id)
    assert saved == agent.session_memory
    assert saved.working_state.covered_through_turn == 2


def test_warm_append_preserves_exact_prefix_until_default_reclaim_thresholds(make_runtime):
    llm = _ScriptedHeadLLM(_read("first"), "First done.", "Warm reply.", _read("second"),
                           "Second done.", "Post-exhale reply.")
    runtime = make_runtime(llm, size=124_000)
    agent = runtime._agent
    agent._clock = _Clock()
    _finish(runtime, "Read first", "First done.")
    first_request = deepcopy(llm.calls[-1])
    composition = agent.context_composition()
    assert composition.reclaimable_tokens >= 25_000
    assert composition.effective_total_tokens < 60_000

    _finish(runtime, "Follow-up", "Warm reply.")
    assert llm.calls[-1] == [*first_request, {"role": "assistant", "content": "First done."},
                             {"role": "user", "content": "Follow-up"}]
    assert llm.resets == 0 and llm.summaries == []
    _finish(runtime, "Read second", "Second done.")
    composition = agent.context_composition()
    assert composition.effective_total_tokens >= 60_000 and composition.reclaimable_tokens >= 25_000

    before = runtime.snapshot()
    _finish(runtime, "Summarize", "Post-exhale reply.")
    _assert_no_tool_io(llm.calls[-1])
    _assert_silent_turn(runtime, before, "Summarize", "Post-exhale reply.")
    assert llm.resets == 1
    assert runtime.snapshot().context_telemetry.last_rebase_reason == "warm_reclaim"
    assert runtime.snapshot().context_telemetry.last_rebase_saved_tokens >= 25_000


def _command(runtime, command):
    ui = SimpleNamespace(runtime=runtime, _drain_runtime_events=lambda: None)
    _handle_command(ui, command)


@pytest.mark.parametrize("entry", ["reload", "load"])
def test_restore_long_chat_consolidates_at_zero_cost_and_survives_restart(make_runtime, entry):
    llm = _ScriptedHeadLLM()
    runtime = make_runtime(llm, durable=True)
    session = runtime.new_chat("long-session")
    history = runtime.state.chat_store
    for index in range(1, 41):
        history.append_turn(session_id=session, user_text=("Constraint: never drop the audit trail."
                            if index == 2 else f"User turn {index}"), assistant_text=f"Reply {index}", state=runtime.state)
    turns = history.load_original_turns(session, limit=0)

    if entry == "reload":
        _command(runtime, r"\reload_context")
    else:
        runtime.new_chat()
        runtime.load_chat(session)
    persisted = history.load_session_memory(session)
    assert persisted.working_state.covered_through_turn == 40
    chapter, = persisted.chapters
    assert (chapter.start_turn, chapter.end_turn) == (1, 8)
    context = deepcopy(runtime._agent.messages)
    assert context[0]["role"] == "system"
    assert [m["role"] for m in context[1:3]] == ["user", "user"]
    assert _WORKING in context[1]["content"] and "never drop the audit trail" in context[1]["content"]
    assert _CONTINUITY in context[2]["content"]
    assert context[3:] == [{"role": role, "content": turn[key]} for turn in turns[8:]
                           for role, key in (("user", "user"), ("assistant", "assistant_final"))]
    assert all(_WORKING not in text and _CONTINUITY not in text for _, text in runtime.snapshot().messages)
    assert runtime.snapshot().context_telemetry.chapter_count == 1

    runtime.new_chat("fresh")
    assert runtime._agent.session_memory == SessionMemorySnapshot()
    runtime.load_chat(session)
    assert runtime._agent.session_memory == persisted
    assert runtime._agent.messages == context
    assert llm.calls == llm.summaries == []
    assert history.load_original_turns(session, limit=0) == turns
    assert runtime.snapshot().messages[-1] == ("System", f"Loaded chat session: {session}")
    runtime.close()

    resumed_llm = _ScriptedHeadLLM("I will keep the audit trail.")
    resumed = make_runtime(resumed_llm, durable=True)
    assert resumed.state.chat_session_id == session
    assert resumed._agent.messages == context
    assert resumed._agent.session_memory == persisted
    assert resumed._agent.last_activity_at == history.latest_turn_timestamp(session)
    assert resumed.snapshot().context_telemetry.has_working_state
    assert resumed.snapshot().context_telemetry.chapter_count == 1
    assert resumed_llm.calls == resumed_llm.summaries == []
    _finish(resumed, "Continue", "I will keep the audit trail.")
    assert resumed_llm.calls[0][1:-1] == [{"role": m["role"], "content": m["content"]} for m in context[1:]]


def test_manual_compact_acknowledges_in_chat_without_rewriting_it(make_runtime):
    llm = _ScriptedHeadLLM(_read(), "Read complete.", "Two.", "Three.", "Four.", "Done.")
    runtime = make_runtime(llm)
    for user, reply in [("Read", "Read complete."), ("2", "Two."), ("3", "Three."), ("4", "Four.")]:
        _finish(runtime, user, reply)
    before = runtime.snapshot()
    _command(runtime, r"\compact")
    after = runtime.snapshot()
    assert after.messages[:-1] == before.messages
    role, confirmation = after.messages[-1]
    assert role == "System" and confirmation.startswith("Context compacted: ~")
    assert "\n" not in confirmation
    assert after.context_telemetry.last_rebase_reason == "manual"
    assert after.context_telemetry.last_rebase_saved_tokens > 0
    assert not after.context_rebase_recent
    assert len(llm.calls) == 5 and llm.summaries == []
    _finish(runtime, "Carry on", "Done.")
    assert _PAYLOAD not in repr(llm.calls[-1])


def test_runaway_brake_keeps_recent_native_gemini_steps_and_signatures(make_runtime):
    model = "gemini-offline"
    llm = OpenAIChatClient(ProviderConfig(
        "fixture", "Offline", "offline-key", "https://generativelanguage.googleapis.com/v1beta/openai/",
        "chat_completions", model, False,
    ))
    requests = []
    keys = iter(("old", "recent", "latest", None))

    def create(**kwargs):
        requests.append(deepcopy(kwargs["messages"]))
        key = next(keys)
        tools = [] if key is None else [SimpleNamespace(
            id=f"call-{key}", function=SimpleNamespace(name=_TOOL, arguments=json.dumps({"key": key})),
            model_extra={"extra_content": {"google": {"thought_signature": f"signature-{key}"}}},
        )]
        message = SimpleNamespace(content="Finished." if key is None else None, tool_calls=tools)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    llm._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    runtime = make_runtime(llm, size=10_600, model=model, context_window=16_000)
    before = runtime.snapshot()
    _finish(runtime, "Inspect evidence", "Finished.")
    final = requests[-1]
    assert len(requests) == 4
    assert not has_unresolved_tool_exchange(final)
    assert [row["tool_call_id"] for row in final if row["role"] == "tool"] == ["call-recent", "call-latest"]
    calls = [call for row in final for call in row.get("tool_calls", [])]
    assert [call["id"] for call in calls] == ["call-recent", "call-latest"]
    assert [call["extra_content"]["google"]["thought_signature"] for call in calls] == [
        "signature-recent", "signature-latest",
    ]
    assert _PAYLOAD + "old" not in repr(final)
    assert final[0] == requests[0][0]
    _assert_silent_turn(runtime, before, "Inspect evidence", "Finished.")
    telemetry = runtime.snapshot().context_telemetry
    assert telemetry.last_rebase_reason == "model_limit" and telemetry.last_rebase_saved_tokens > 0


def test_anthropic_replays_exact_recent_pairs_after_brake_then_drops_them_on_idle(make_runtime):
    model = "claude-offline"
    llm = AnthropicMessagesClient(ProviderConfig(
        "fixture", "Offline", "offline-key", None, "anthropic_messages", model, False,
    ))
    requests = []
    replies = iter([
        [{"type": "thinking", "thinking": "inspect", "signature": f"opaque-{key}"},
         {"type": "tool_use", "id": f"call-{key}", "name": _TOOL, "input": {"key": key}}]
        for key in ("old", "recent", "latest")
    ] + [[{"type": "text", "text": text}] for text in ("Finished.", "", "Continued.")])

    def stream(**kwargs):
        requests.append(deepcopy(kwargs))
        blocks = next(replies)
        message = Message.model_validate({
            "id": f"message-{len(requests)}", "type": "message", "role": "assistant", "model": model,
            "content": blocks, "stop_reason": "tool_use" if len(blocks) > 1 else "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 90},
        })
        return nullcontext(SimpleNamespace(get_final_message=lambda: message, request_id=message.id))

    llm._client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    runtime = make_runtime(llm, size=10_600, model=model, context_window=16_000)
    clock = _Clock()
    runtime._agent._clock = clock
    _finish(runtime, "Inspect evidence", "Finished.")
    assert len(requests) == 4
    assert runtime.snapshot().context_telemetry.last_rebase_reason == "model_limit"
    assert runtime.snapshot().context_telemetry.cache_hit_pct == 47
    last = requests[-1]["messages"]
    blocks = [block for row in last if isinstance(row["content"], list) for block in row["content"]]
    assert [block["id"] for block in blocks if block["type"] == "tool_use"] == [
        "call-recent", "call-latest",
    ]
    assert [block["tool_use_id"] for block in blocks if block["type"] == "tool_result"] == [
        "call-recent", "call-latest",
    ]
    assert [block["signature"] for block in blocks if block["type"] == "thinking"] == [
        "opaque-recent", "opaque-latest",
    ]
    assert "call-old" not in repr(last)

    before = runtime.snapshot()
    clock.advance(minutes=20)
    _finish(runtime, "Continue", "Continued.")
    assert len(requests) == 6
    for request in requests[-2:]:
        _assert_no_tool_io(request["messages"])
        assert "tool_use" not in repr(request["messages"]) and "opaque-" not in repr(request["messages"])
    assert requests[-1]["system"] == requests[0]["system"]
    _assert_silent_turn(runtime, before, "Continue", "Continued.")
    assert runtime.snapshot().context_telemetry.last_rebase_reason == "idle"


def test_runaway_brake_stops_without_sending_an_irreducible_request(make_runtime):
    llm = _ScriptedHeadLLM(_native_read("oversize"), "Recovered.", native=True)
    runtime = make_runtime(llm, size=32_000, context_window=16_000)
    _finish(runtime, "Inspect evidence",
            "Error: Context safety limit reached; the remaining tool steps are too large to continue.")
    assert len(llm.calls) == 1  # The protected latest result did not go over the wire.
    _finish(runtime, "Try a smaller task", "Recovered.")
    assert "call-oversize" not in repr(llm.calls[-1])


@pytest.mark.parametrize("provider_pending", [False, True])
def test_unresolved_exchange_blocks_all_in_place_rebase_side_effects(make_runtime, provider_pending):
    llm = _ScriptedHeadLLM()
    runtime = make_runtime(llm, durable=True)
    agent = runtime._agent
    runtime.new_chat()
    if provider_pending:
        agent._pending_native_tool_calls = [object()]
    else:
        agent.messages.extend([{"role": "user", "content": "Open turn"},
                               {"role": "assistant", "content": None, "tool_calls": [{"id": "pending"}]}])
    before = runtime.snapshot()
    messages = deepcopy(agent.messages)
    resets = llm.resets
    decision = agent.rebase_context(manual=True, saved_turns=[{"user": "Old task", "assistant_final": "Done"}])
    assert decision.action == "preserve_protocol"
    assert agent.compact_context(force=True) is None
    assert agent.session_memory == SessionMemorySnapshot()
    assert agent.messages == messages and runtime.snapshot() == before
    assert llm.resets == resets and llm.calls == llm.summaries == []


def test_clean_rebase_checkpoint_survives_failure_before_next_completed_turn(make_runtime):
    llm = _ScriptedHeadLLM(_read(), "Completed read.", RuntimeError("offline"))
    runtime = make_runtime(llm, durable=True)
    clock = _Clock()
    runtime._agent._clock = clock
    _finish(runtime, "Read", "Completed read.")
    completed_run = runtime.snapshot().run.run_id
    clock.advance(minutes=20)
    _finish(runtime, "Failed follow-up", "Error: Model request failed: offline")
    _assert_no_tool_io(llm.calls[-1])
    runtime.close()

    resumed_llm = _ScriptedHeadLLM("Recovered.")
    resumed = make_runtime(resumed_llm, durable=True)
    assert resumed._context_run_id == completed_run
    assert "Failed follow-up" not in repr(resumed._agent.messages)
    _finish(resumed, "Resume", "Recovered.")
    _assert_no_tool_io(resumed_llm.calls[-1])


def test_responses_managed_chain_stays_warm_then_resets_at_measured_model_limit(make_runtime):
    llm = OpenAIResponsesClient(ProviderConfig("fixture", "Offline", "offline-key", None, "responses", "offline", False))
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        index = len(requests)
        return SimpleNamespace(id=f"response-{index}", output=[], output_text=f"Reply {index}",
                               usage={"input_tokens": 8_000 if index == 2 else 100})

    llm._client = SimpleNamespace(responses=SimpleNamespace(create=create))
    runtime = make_runtime(llm, context_window=16_000)
    assert not llm.local_replay_configured
    _finish(runtime, "First", "Reply 1")
    _finish(runtime, "Second", "Reply 2")
    assert requests[1]["previous_response_id"] == "response-1"
    assert requests[1]["input"] == [{"role": "user", "content": "Second"}]
    before = runtime.snapshot()
    assert before.context_telemetry.reclaimable_tokens == 0
    _finish(runtime, "Third", "Reply 3")
    assert "previous_response_id" not in requests[-1]
    assert requests[-1]["instructions"] == requests[0]["instructions"]
    assert requests[-1]["input"][-5:] == [{"role": role, "content": text} for role, text in (
        ("user", "First"), ("assistant", "Reply 1"), ("user", "Second"),
        ("assistant", "Reply 2"), ("user", "Third"),
    )]
    _assert_silent_turn(runtime, before, "Third", "Reply 3")
    assert runtime.snapshot().context_telemetry.last_rebase_reason == "model_limit"


def test_responses_managed_brake_keeps_instructions_and_detaches_failed_exchange(make_runtime):
    llm = OpenAIResponsesClient(ProviderConfig("fixture", "Offline", "offline-key", None, "responses", "offline", False))
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        index = len(requests)
        call = SimpleNamespace(type="function_call", call_id=f"call-{index}", name=_TOOL, arguments="{}")
        return SimpleNamespace(id=f"response-{index}", output=[call] if index in (1, 3) else [],
                               output_text=f"Reply {index}", usage={"input_tokens": 6_500 if index == 3 else 100})

    llm._client = SimpleNamespace(responses=SimpleNamespace(create=create))
    runtime = make_runtime(llm, size=10_600, context_window=16_000)
    _finish(runtime, "First", "Reply 2")
    assert requests[1]["input"][0]["call_id"] == "call-1"
    assert requests[1]["instructions"] == requests[0]["instructions"]
    assert requests[1]["instructions"].startswith(_SYSTEM)

    context = deepcopy(runtime._agent.messages)
    _finish(runtime, "Oversized branch",
            "Error: Context safety limit reached; the remaining tool steps are too large to continue.")
    assert len(requests) == 3  # Don't send the pending output or trim its managed chain.
    assert runtime._agent.messages == context
    assert runtime._agent._pending_native_tool_calls is None
    _finish(runtime, "New instruction", "Reply 4")
    assert requests[-1]["previous_response_id"] == "response-2"
    assert requests[-1]["input"] == [{"role": "user", "content": "New instruction"}]


def test_staging_server_round_trips_real_head_telemetry_after_scripted_turn(make_runtime):
    runtime = make_runtime(_ScriptedHeadLLM("Staging reply."))
    token = "offline-token-" + "x" * 32
    url = "http://127.0.0.1"
    remote = RemoteRuntimeClient(url, token)
    with TestClient(create_server(runtime, token=token), base_url=url,
                    headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.get("/v1/health")
        assert response.status_code == 200 and response.json()["closed"] is False
        health = response.json()
        initial = client.get("/v1/snapshot")
        assert initial.status_code == 200
        remote._ingest(initial.json())
        assert remote.snapshot().context_telemetry.tokens > 0

        response = client.post("/v1/commands", json={
            "request_id": uuid4().hex, "server_id": health["server_id"],
            "operation": "submit", "arguments": {"text": "Staging turn"},
        })
        assert response.status_code == 200, response.text
        assert runtime.wait_for_idle(5)
        response = client.get("/v1/snapshot")
        assert response.status_code == 200
        frame = response.json()
        remote._ingest(frame)
        assert remote.snapshot().messages == (("You", "Staging turn"), ("AI", "Staging reply."))
        assert remote.snapshot().run.status == "completed"
        assert remote.snapshot().context_telemetry == remote.state.context_telemetry == runtime.snapshot().context_telemetry
        assert frame["snapshot"]["context_telemetry"] == remote.state.context_telemetry.to_dict()
