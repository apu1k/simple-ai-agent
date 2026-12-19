"""End-to-end integration tests for the Head-agent Stateful Elastic Context Harness."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core.context_harness import ContextPolicy, SessionMemorySnapshot
from core.context_rebase import _WORKING_HEADER as WORKING_STATE_MARKER
from core.tool_registry import ToolRegistry
from core.tools.base import ToolResult
from llm.base import LLMClient
from runtime.chat_store import ChatStore
from runtime.service import AgentRuntime
from runtime.state import AgentState


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class _ScriptedHeadLLM(LLMClient):
    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[list[dict]] = []
        self.resets = 0
        self.last_usage = None

    def reset_conversation(self) -> None:
        self.resets += 1

    def chat(self, messages: list[dict], *, tools=None, tool_choice=None) -> str:
        self.calls.append([dict(m) for m in messages])
        if not self._replies:
            return "done"
        return self._replies.pop(0)


def _make_runtime(tmp_path: Path, llm: LLMClient) -> AgentRuntime:
    from core.agent import Agent

    state = AgentState(cwd=tmp_path, chat_store=ChatStore(tmp_path / "chat_history"))
    registry = ToolRegistry()
    registry.register_tool(
        name="big_read",
        description="Return a large deterministic output.",
        input_schema={"type": "object", "properties": {}, "required": []},
        handler=lambda **_: ToolResult(status="success", observation="X" * 24_000),
    )
    runtime = AgentRuntime(
        state=state,
        llm=llm,
        agent_factory=lambda _state, client, **kwargs: Agent(
            client,
            registry,
            system_prompt="You are a helpful test assistant.",
            **kwargs,
        ),
    )
    runtime.initialize()
    return runtime


def test_idle_rebase_destroys_dead_tools_preserves_visible_chat_and_stays_quiet(tmp_path: Path):
    clock = _Clock(datetime(2026, 6, 1, 9, 0, tzinfo=UTC))
    llm = _ScriptedHeadLLM([
        json.dumps({"action": "big_read", "input": {}}),
        "Finished reading the big dump. Constraint: never touch legacy.py.",
        "Good morning — still respecting the constraint on legacy.py.",
    ])
    runtime = _make_runtime(tmp_path, llm)
    agent = runtime._agent
    assert agent is not None
    agent._clock = clock
    agent.context_policy = ContextPolicy(
        idle_threshold_minutes=20.0,
        min_idle_reclaim_tokens=1_000,
    )

    runtime.submit("Read the big file and remember never to touch legacy.py.")
    assert runtime.wait_for_idle(timeout=5.0)
    visible_before = list(runtime.snapshot().messages)
    assert any("TOOL RESULT" in str(m.get("content", "")) for m in agent.messages)

    # Simulate coming back 30 minutes later (cold-cache idle trigger).
    clock.advance(minutes=30)
    runtime.submit("What constraint are we keeping?")
    assert runtime.wait_for_idle(timeout=5.0)

    # 1. Dead tool output was completely destroyed (zero zombie labels!).
    sent_on_morning_turn = llm.calls[-1]
    assert not any("TOOL RESULT" in str(m.get("content", "")) for m in sent_on_morning_turn)
    assert not any("[elided" in str(m.get("content", "")).lower() for m in sent_on_morning_turn)
    # 2. Provider conversation chain was reset cleanly.
    assert llm.resets >= 1
    # 3. Visible UI chat was NEVER rewritten or spammed with compaction bubbles.
    visible_after = list(runtime.snapshot().messages)
    assert visible_after[: len(visible_before)] == visible_before
    assert not any(
        "Context compaction" in text or "CONTEXT COMPACTION" in text
        for _role, text in visible_after
    )
    # 4. Quiet telemetry captured the idle rebase savings.
    telemetry = runtime.snapshot().context_telemetry
    assert telemetry.last_rebase_reason == "idle"
    assert telemetry.last_rebase_saved_tokens > 0


def test_warm_append_stays_untouched_until_reclaimable_threshold_fires(tmp_path: Path):
    clock = _Clock(datetime(2026, 6, 1, 9, 0, tzinfo=UTC))
    llm = _ScriptedHeadLLM([
        json.dumps({"action": "big_read", "input": {}}),
        "Turn 1 complete.",
        "Turn 2 warm reply.",
        json.dumps({"action": "big_read", "input": {}}),
        "Turn 3 complete.",
        "Turn 4 post-exhale reply.",
    ])
    runtime = _make_runtime(tmp_path, llm)
    agent = runtime._agent
    assert agent is not None
    agent._clock = clock
    # Low warm threshold so 2 big_read dumps (~12k tokens) trigger warm_reclaim cleanly,
    # while 1 big_read dump (~6k tokens) stays strictly append-only.
    agent.context_policy = ContextPolicy(
        warm_soft_threshold_tokens=9_000,
        min_warm_reclaim_tokens=4_000,
        working_evidence_budget_tokens=1_000,
    )

    runtime.submit("Turn 1: read big dump")
    assert runtime.wait_for_idle(timeout=5.0)
    assert llm.resets == 0

    # Turn 2 stays warm & append-only (total < 9k): tool output remains untouched for cache hit.
    clock.advance(minutes=1)
    runtime.submit("Turn 2: follow-up")
    assert runtime.wait_for_idle(timeout=5.0)
    assert llm.resets == 0
    assert any("X" * 500 in str(m.get("content", "")) for m in llm.calls[-1])

    # Turn 3 adds another 24k tool dump -> total > 9k & reclaimable > 4k.
    clock.advance(minutes=1)
    runtime.submit("Turn 3: second big dump")
    assert runtime.wait_for_idle(timeout=5.0)

    # Turn 4 triggers warm_reclaim exhale without touching visible UI chat.
    visible_before = list(runtime.snapshot().messages)
    clock.advance(minutes=1)
    runtime.submit("Turn 4: summarize")
    assert runtime.wait_for_idle(timeout=5.0)

    assert llm.resets >= 1
    assert runtime.snapshot().context_telemetry.last_rebase_reason == "warm_reclaim"
    assert list(runtime.snapshot().messages)[: len(visible_before)] == visible_before


def test_reload_context_and_load_chat_preserve_overflow_turns_in_continuity_chapters(tmp_path: Path):
    llm = _ScriptedHeadLLM([])
    runtime = _make_runtime(tmp_path, llm)
    session_id = runtime.state.chat_store.new_session(runtime.state, title="long-session")
    runtime.state.chat_session_id = session_id

    # Seed 40 saved turns (>32 window) so turns 1..8 overflow into a continuity chapter.
    for index in range(1, 41):
        user_text = (
            "Constraint: never drop the audit trail on turns 1-8."
            if index == 2
            else f"User turn {index}"
        )
        runtime.state.chat_store.append_turn(
            session_id=session_id,
            user_text=user_text,
            assistant_text=f"Assistant reply {index}.",
            state=runtime.state,
        )

    runtime.reload_context()
    assert llm.calls == []  # $0 deterministic consolidation — zero paid LLM calls!

    persisted = runtime.state.chat_store.load_session_memory(session_id)
    assert isinstance(persisted, SessionMemorySnapshot)
    assert len(persisted.chapters) == 1
    assert persisted.chapters[0].start_turn == 1
    assert persisted.chapters[0].end_turn == 8
    assert persisted.working_state is not None
    assert persisted.working_state.covered_through_turn == 40

    # Model context includes the continuity memory block plus the 32 recent turns.
    agent = runtime._agent
    assert agent is not None
    memory_msgs = [
        m for m in agent.messages
        if isinstance(m.get("content"), str) and WORKING_STATE_MARKER in m["content"]
    ]
    assert len(memory_msgs) == 1
    assert "never drop the audit trail" in memory_msgs[0]["content"]
    assert runtime.snapshot().context_telemetry.chapter_count == 1
    assert runtime.snapshot().context_telemetry.has_working_state is True

    # Reloading via load_chat restores the exact persisted memory without re-consolidating.
    runtime.new_chat("fresh")
    assert runtime._agent.session_memory.chapters == ()
    runtime.load_chat(session_id)
    assert len(runtime._agent.session_memory.chapters) == 1
    assert runtime._agent.last_activity_at is not None
