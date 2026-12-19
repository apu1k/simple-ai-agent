"""Runtime integration of context compaction, entirely offline."""
from types import SimpleNamespace

import pytest

from core.agent import Agent
from core.context_compaction import (
    COMPACTION_SUMMARY_KEY,
    INTERNAL_USER_KEY,
    TOOL_RESULT_SUMMARY_KEY,
    CompactionSettings,
)
from core.tool_registry import ToolRegistry, ToolSpec
from runtime.persistence import validate_checkpoint
from runtime.service import AgentRuntime
from tests.runtime_helpers import make_runtime

BIG = "x" * 4_000
SUMMARY = 'TOOL RESULT: read_file path="notes.txt" (returned)'


@pytest.fixture
def compaction_runtime(tmp_path):
    fixture, _ = make_runtime(tmp_path)
    state = fixture.state
    fixture.close()
    llm = SimpleNamespace(
        supports_native_tools=False, last_usage=None,
        chat=lambda messages, tools=None, tool_choice=None: "done",
    )
    runtime = AgentRuntime(
        state=state, llm=llm,
        agent_factory=lambda **kwargs: Agent("fixture system", tool_registry=ToolRegistry(), **kwargs),
    )
    runtime.initialize()
    runtime._agent.context_policy = None  # Exercise legacy CompactionSettings path directly.
    try:
        yield runtime, runtime._agent
    finally:
        runtime.close()


def seed_tool_turns(agent, count):
    for index in range(count):
        agent.messages.extend([
            {"role": "user", "content": f"q{index}"},
            {"role": "user", "content": f"TOOL RESULT (read_file): {BIG}",
             TOOL_RESULT_SUMMARY_KEY: SUMMARY},
            {"role": "assistant", "content": f"a{index}"},
        ])


def test_manual_compaction_masks_old_output_reports_and_captures_context(compaction_runtime):
    runtime, agent = compaction_runtime
    agent.compaction_settings = None  # manual compaction ignores the automatic switch
    seed_tool_turns(agent, 4)
    cursor = runtime.snapshot().sequence

    runtime.compact_context()

    # Config defaults keep the last 3 turns; only q0's result is elided.
    tool_results = [m["content"] for m in agent.messages if m["content"].startswith("TOOL RESULT")]
    assert tool_results == [SUMMARY, *([f"TOOL RESULT (read_file): {BIG}"] * 3)]
    snapshot = runtime.snapshot()
    [(role, text)] = snapshot.messages
    assert role == "System"
    assert text.startswith("Context compacted: ~") and text.endswith("tokens freed.")
    assert "\n" not in text
    assert snapshot.context_telemetry.last_rebase_reason == "manual"
    assert snapshot.context_telemetry.last_rebase_saved_tokens > 0
    assert not snapshot.context_rebase_recent
    assert runtime._context["messages"] == agent.messages[1:]
    kinds = [event.kind for event in runtime.events_since(cursor)]
    assert "tool" in kinds and "message" in kinds


def test_manual_compaction_without_old_output_reports_nothing_to_elide(compaction_runtime):
    runtime, agent = compaction_runtime
    seed_tool_turns(agent, 2)
    before = [dict(m) for m in agent.messages]

    runtime.compact_context()

    assert agent.messages == before
    role, text = runtime.snapshot().messages[-1]
    assert role == "System" and text.startswith("Context compaction: nothing to elide")


def test_automatic_compaction_is_logged_but_never_shown_in_chat(compaction_runtime):
    runtime, agent = compaction_runtime
    agent.compaction_settings = CompactionSettings(
        trigger_tokens=1_000, keep_recent_turns=1, min_result_chars=1_000, min_savings_tokens=500,
    )
    seed_tool_turns(agent, 2)
    cursor = runtime.snapshot().sequence

    runtime.submit("next")
    assert runtime.wait_for_idle(5)

    snapshot = runtime.snapshot()
    assert snapshot.messages == (("You", "next"), ("AI", "done"))
    events = runtime.events_since(cursor)
    assert not any(e.kind == "message" and e.role == "System" for e in events)
    assert any(e.kind == "tool" and e.text.startswith("CONTEXT COMPACTION:") for e in events)
    assert agent.messages[2]["content"] == SUMMARY
    assert agent.messages[5]["content"] == f"TOOL RESULT (read_file): {BIG}"
    telemetry = snapshot.context_telemetry
    assert telemetry.last_rebase_reason == "model_limit"
    assert telemetry.last_rebase_at
    assert telemetry.last_rebase_saved_tokens > 0
    assert telemetry.reclaimable_tokens > 0  # Formerly protected turn is now eligible.
    assert snapshot.context_rebase_recent

    agent.compaction_settings = None
    runtime.submit("normal follow-up")
    assert runtime.wait_for_idle(5)
    later = runtime.snapshot()
    assert not later.context_rebase_recent
    assert later.context_telemetry.last_rebase_at == telemetry.last_rebase_at


def test_mid_turn_elision_is_also_quiet(compaction_runtime):
    runtime, agent = compaction_runtime
    agent.compaction_settings = CompactionSettings(trigger_tokens=1_800, min_result_chars=1_000)
    agent.registry.register(ToolSpec("read_file", lambda: BIG, "fixture tool", {}))
    replies = iter(['{"action":"read_file","input":{}}'] * 2 + ["done"])
    agent.llm.chat = lambda *args, **kwargs: next(replies)

    runtime.submit("use two tool batches")
    assert runtime.wait_for_idle(5)

    snapshot = runtime.snapshot()
    assert snapshot.messages == (("You", "use two tool batches"), ("AI", "done"))
    assert snapshot.context_rebase_recent
    assert snapshot.context_telemetry.last_rebase_saved_tokens > 0


def test_compaction_keeps_provider_chain_and_does_not_claim_savings(compaction_runtime):
    runtime, agent = compaction_runtime
    agent.llm.has_provider_managed_context = True
    seed_tool_turns(agent, 4)
    before = list(agent.messages)
    assert agent.compact_context(force=True) is None
    runtime.compact_context()
    assert agent.messages == before
    assert agent.llm.has_provider_managed_context is True
    role, message = runtime.snapshot().messages[-1]
    assert role == "System" and "provider-side chain" in message
    assert runtime.snapshot().context_telemetry.last_rebase_at is None
    assert "\\reload_context" in message


def test_manual_layer1_notifies_and_restores_a_valid_checkpoint(tmp_path):
    def open_runtime():
        fixture, _ = make_runtime(tmp_path)
        state = fixture.state
        fixture.close()
        # No summarizer: a normally supported chat call returns invalid summary text.
        llm = SimpleNamespace(supports_native_tools=False)

        def chat(*args, **kwargs):
            llm.last_usage = {"prompt_tokens": 500, "prompt_tokens_details": {"cached_tokens": 400}}
            return "done"

        llm.chat = chat
        runtime = AgentRuntime(
            state=state, llm=llm, persistence_path=tmp_path / "compacted.sqlite3",
            agent_factory=lambda **kwargs: Agent(
                "fixture system", tool_registry=ToolRegistry(),
                compaction_settings=CompactionSettings(keep_recent_turns=1), **kwargs,
            ),
        )
        runtime.initialize()
        return runtime

    runtime = open_runtime()
    try:
        agent = runtime._agent
        assert agent is not None
        agent.messages.extend([
            {"role": "user", "content": "Avoid overwriting the source. " + BIG},
            {"role": "assistant", "content": "Source left in place."},
            {"role": "user", "content": "Most recent request"},
            {"role": "assistant", "content": "Most recent reply"},
        ])
        runtime.compact_context()
        role, notice = runtime.snapshot().messages[-1]
        assert role == "System" and "tokens freed" in notice
        assert any(e.kind == "tool" and "Layer 1 summarized 2 messages (deterministic fallback)" in e.text
                   for e in runtime.events_since(0))
        # The isolated summary request was measured, but isn't the chat's input.
        telemetry = runtime.snapshot().context_telemetry
        assert telemetry.tokens_source == "estimated" and telemetry.cache_hit_pct is None
        assert runtime._store is not None
        saved = runtime._store.load()
        assert saved is not None
        validate_checkpoint(saved)
        compacted = saved["context"]["messages"]
        assert compacted[0][COMPACTION_SUMMARY_KEY] and compacted[0][INTERNAL_USER_KEY]
        assert "Avoid overwriting the source" in compacted[0]["content"]
    finally:
        runtime.close()

    restored = open_runtime()
    try:
        assert restored._agent is not None
        assert restored._agent.messages[1:] == compacted
        assert restored.submit("follow up") is not None
        assert restored.wait_for_idle(5)
        assert ("AI", "done") in restored.snapshot().messages
    finally:
        restored.close()
