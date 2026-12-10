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
from core.tool_registry import ToolRegistry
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
    role, text = runtime.snapshot().messages[-1]
    assert role == "System"
    assert text.startswith("Context compaction: elided 1 old tool result(s)")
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


def test_automatic_compaction_during_a_run_is_shown_as_system_message(compaction_runtime):
    runtime, agent = compaction_runtime
    agent.compaction_settings = CompactionSettings(
        trigger_tokens=1_000, keep_recent_turns=1, min_result_chars=1_000, min_savings_tokens=500,
    )
    seed_tool_turns(agent, 2)

    runtime.submit("next")
    assert runtime.wait_for_idle(5)

    messages = runtime.snapshot().messages
    assert ("You", "next") in messages and ("AI", "done") in messages
    assert any(role == "System" and text.startswith("Context compaction: elided 1 old tool result(s)")
               for role, text in messages)
    assert agent.messages[2]["content"] == SUMMARY
    assert agent.messages[5]["content"] == f"TOOL RESULT (read_file): {BIG}"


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
    assert role == "System" and "Local edits would not shrink it" in message
    assert "\\reload_context" in message


def test_manual_layer1_notifies_and_restores_a_valid_checkpoint(tmp_path):
    def open_runtime():
        fixture, _ = make_runtime(tmp_path)
        state = fixture.state
        fixture.close()
        # No summarizer: a normally supported chat call returns invalid summary text.
        llm = SimpleNamespace(supports_native_tools=False, chat=lambda *args, **kwargs: "done")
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
        assert role == "System" and "Layer 1 summarized 2 messages (deterministic fallback)" in notice
        assert "tokens freed" in notice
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
