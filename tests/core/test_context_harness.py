"""Rebase, cross-provider protocol, memory retention and crash recovery."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from core import working_state
from core._context_tokens import message_tokens
from core.context_compaction import (
    INTERNAL_USER_KEY,
    TOOL_RESULT_SUMMARY_KEY,
    provider_messages,
)
from core.context_harness import (
    ContextComposition,
    ContextPolicy,
    ContinuityChapter,
    RebaseDecision,
    SessionMemorySnapshot,
    WorkingState,
)
from core.context_rebase import (
    build_rebased_context,
    choose_rebase_action,
    compose_context,
    has_unresolved_tool_exchange,
    select_dialogue_split,
    truncate_runaway_turn,
)
from core.working_state import (
    consolidate_session_memory,
    load_session_memory,
    save_session_memory,
)
from llm.anthropic_transcript import NATIVE_KEY, replayable_native_indices
from llm.responses_transcript import RESULT_OVERRIDES_KEY, entry, for_responses

POLICY = ContextPolicy()
EMPTY = SessionMemorySnapshot()
SYSTEM = {"role": "system", "content": "Stable system prompt"}


def _user(text):
    return {"role": "user", "content": text}


def _assistant(text):
    return {"role": "assistant", "content": text}


def _turn(user, answer):
    return {"user": user, "assistant_final": answer}


@pytest.mark.parametrize(("total", "reclaimable", "idle", "manual", "pending", "context_limit", "expected"), [
    (92_000, 4_000, 0, False, False, 128_000, ("append", "none", 0)),
    (85_000, 65_000, 0, False, False, 128_000, ("rebase_working", "warm_reclaim", 2)),
    (85_000, 65_000, 20, False, False, 128_000, ("rebase_clean", "idle", 0)),
    (4_100, 4_000, 480, False, False, 128_000, ("rebase_clean", "idle", 0)),
    (4_100, 3_999, 480, False, False, 128_000, ("append", "none", 0)),
    (60_000, 25_000, 19.9, False, False, 128_000, ("rebase_working", "warm_reclaim", 2)),
    (59_999, 25_000, 0, False, False, 128_000, ("append", "none", 0)),
    (60_000, 24_999, 0, False, False, 128_000, ("append", "none", 0)),
    (102_399, 0, 0, False, False, 128_000, ("append", "none", 0)),
    (102_400, 4_000, 480, False, False, 128_000, ("rebase_required", "model_limit", 1)),
    (20_000, 0, 480, False, False, 32_000, ("rebase_required", "model_limit", 1)),
    (120_000, 90_000, 480, True, False, 128_000, ("rebase_clean", "manual", 0)),
    (120_000, 90_000, 480, True, True, 128_000, ("preserve_protocol", "none", 0)),
])
def test_trigger_priority(total, reclaimable, idle, manual, pending, context_limit, expected):
    composition = ContextComposition(estimated_total_tokens=total, reclaimable_tokens=reclaimable,
                                     model_context_limit=context_limit)
    decision = choose_rebase_action(composition, idle_minutes=idle, manual_rebase=manual,
                                   has_unresolved_tool_exchange=pending)
    assert (decision.action, decision.reason, decision.keep_recent_tool_turns) == expected
    assert decision.composition is composition


def _tool_step(provider, identifier, body):
    name = f"tool_label_{identifier}"
    arg = f"obsolete_arg_{identifier}"
    if provider == "standard":
        return [
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": identifier, "type": "function", "function": {"name": name, "arguments": arg}},
            ]},
            {"role": "tool", "tool_call_id": identifier, "name": name, "content": body},
        ]
    if provider == "textual":
        return [
            _assistant(json.dumps({"action": name, "input": {"fixture": arg}})),
            {**_user(f"TOOL RESULT ({name}): {body}"), TOOL_RESULT_SUMMARY_KEY: name},
        ]
    if provider in ("responses", "raw_responses"):
        output = [
            {"type": "reasoning", "encrypted_content": f"signature-{identifier}"},
            {"type": "function_call", "call_id": identifier, "name": name, "arguments": arg},
        ]
        results = [{"type": "function_call_output", "call_id": identifier, "output": body}]
        if provider == "raw_responses":
            return [*output, *results]
        return [entry("output", "scope", output), entry("results", "scope", results)]
    if provider == "anthropic":
        return [
            {"role": "assistant", NATIVE_KEY: "model", "content": [
                {"type": "thinking", "signature": f"signature-{identifier}"},
                {"type": "tool_use", "id": identifier, "name": name, "input": {"fixture": arg}},
            ]},
            {"role": "user", NATIVE_KEY: "model", "content": [
                {"type": "tool_result", "tool_use_id": identifier, "content": body},
            ]},
        ]
    assert provider == "gemini"
    return [
        {"role": "model", "parts": [{"functionCall": {"name": name, "args": {"fixture": arg}},
                                     "thoughtSignature": f"signature-{identifier}"}]},
        {"role": "user", "parts": [{"functionResponse": {"name": name, "response": {"value": body}}}]},
    ]


def _provider_dialogue(provider, user, final):
    if provider == "gemini":
        return {"role": "user", "parts": [{"text": user}]}, {"role": "model", "parts": [{"text": final}]}
    if provider in ("responses", "raw_responses"):
        raw_final = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": final}]}
        if provider == "raw_responses":
            return {"type": "message", "role": "user", "content": user}, raw_final
        return _user(user), entry("output", "scope", [raw_final])
    return _user(user), _assistant(final)


_PROVIDERS = ("standard", "textual", "responses", "raw_responses", "anthropic", "gemini")


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_overnight_resume_removes_all_closed_tool_io(provider):
    saved = [_turn("Inspect the queue.\nDo not restart it.", "The queue is healthy. Still need to review the backlog.")]
    prompt, final = _provider_dialogue(provider, saved[0]["user"], saved[0]["assistant_final"])
    live = [SYSTEM, prompt, *_tool_step(provider, "dead", "DEAD_BODY" * 2_100), final]
    before = deepcopy(live)
    composition = compose_context(live, tools=[{"name": "current_tool"}])
    assert composition.system_and_tools_tokens > message_tokens(SYSTEM)
    assert composition.dialogue_tokens > 0
    assert composition.active_tool_tokens == composition.reclaimable_tokens >= 4_000
    assert not has_unresolved_tool_exchange(live)
    decision = choose_rebase_action(composition, idle_minutes=8 * 60)
    assert decision.action == "rebase_clean"

    memory = consolidate_session_memory(EMPTY, saved, select_dialogue_split(saved))
    rebuilt = build_rebased_context(saved, memory, decision=decision, live_messages=live)
    assert rebuilt[0] == SYSTEM and rebuilt[-2:] == [_user(saved[0]["user"]), _assistant(saved[0]["assistant_final"])]
    assert "Still need to review the backlog." in rebuilt[1]["content"]
    assert rebuilt[1][INTERNAL_USER_KEY]
    assert not any(marker in repr(rebuilt) for marker in (
        "tool_label_", "obsolete_arg_", "DEAD_BODY", "TOOL RESULT", "tool_calls", "signature-dead",
    ))
    assert compose_context(rebuilt).active_tool_tokens == 0
    assert compose_context(rebuilt).working_state_tokens > 0
    assert live == before


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_active_steps_survive_whole_within_both_budgets(provider):
    first = _tool_step(provider, "first", "first observation")
    second = _tool_step(provider, "second", "second observation")
    third = _tool_step(provider, "third", "third observation")
    user, _ = _provider_dialogue(provider, "Continue inspection", "unused")
    live = [SYSTEM, user, *first, *second, *third]
    assert not has_unresolved_tool_exchange(live)
    assert compose_context(live).reclaimable_tokens == 0
    cost = sum(map(message_tokens, second + third))
    decision = RebaseDecision("rebase_working", "warm_reclaim", keep_recent_tool_turns=99)
    assert build_rebased_context([], EMPTY, replace(POLICY, working_evidence_budget_tokens=cost),
                                 decision=decision, live_messages=live) == [SYSTEM, user, *second, *third]
    assert build_rebased_context([], EMPTY, replace(POLICY, working_evidence_budget_tokens=cost - 1),
                                 decision=decision, live_messages=live) == [SYSTEM, user, *third]
    too_small = sum(map(message_tokens, third)) - 1
    assert build_rebased_context([], EMPTY, replace(POLICY, working_evidence_budget_tokens=too_small),
                                 decision=decision, live_messages=live) == [SYSTEM, user]
    assert build_rebased_context([], EMPTY, live_messages=live) == [SYSTEM, user]

    incomplete = live[:-1]
    assert has_unresolved_tool_exchange(incomplete)
    assert build_rebased_context([], EMPTY, decision=decision, live_messages=incomplete) == incomplete


def test_real_active_context_composition_does_not_count_open_debugging_as_reclaimable():
    live = [SYSTEM, _user("Completed task"), *_tool_step("standard", "closed", "x" * 16_000), _assistant("Done"),
            _user("Debug active task"), *_tool_step("standard", "open", "y" * 340_000)]
    composition = compose_context(live, measured_input_tokens=92_000)
    assert 4_000 <= composition.reclaimable_tokens < 4_200
    assert composition.effective_total_tokens == 92_000
    assert choose_rebase_action(composition).action == "append"

    live.append(_assistant("Debugging complete"))
    composition = compose_context(live)
    assert composition.reclaimable_tokens > 65_000
    assert choose_rebase_action(composition).action == "rebase_working"


@pytest.mark.parametrize(("usage", "expected"), [
    ({"prompt_tokens": 50_000, "prompt_tokens_details": {"cached_tokens": 33_000}}, (50_000, 33_000, 17_000)),
    ({"input_tokens": 50_000, "input_tokens_details": {"cached_tokens": 33_000}}, (50_000, 33_000, 17_000)),
    ({"input_tokens": 10_000, "cache_read_input_tokens": 33_000, "cache_creation_input_tokens": 7_000},
     (50_000, 33_000, 17_000)),
    ({"promptTokenCount": 50_000, "cachedContentTokenCount": 33_000}, (50_000, 33_000, 17_000)),
])
def test_provider_usage_calibrates_total_not_reclaimable(usage, expected):
    composition = compose_context([SYSTEM, _user("hello")], usage=usage, model_context_limit=50_000)
    assert (composition.measured_input_tokens, composition.measured_cached_tokens,
            composition.measured_uncached_tokens) == expected
    assert composition.cache_hit_ratio == 0.66
    assert composition.reclaimable_tokens == 0
    assert choose_rebase_action(composition).reason == "model_limit"
    assert choose_rebase_action(composition, model_context_limit=200_000).action == "append"
    explicit = compose_context([SYSTEM], measured_cached_tokens=50, measured_uncached_tokens=10)
    assert explicit.effective_total_tokens == 60


def test_replay_overrides_and_parallel_call_protocol():
    first, results = _tool_step("responses", "one", "x" * 20_000)
    overridden = {**results, RESULT_OVERRIDES_KEY: {"one": "already masked"}}
    assert compose_context([first, overridden]).active_tool_tokens < 200
    assert for_responses(provider_messages([first, overridden]), "scope")[-1]["output"] == "already masked"
    extra, extra_results = _tool_step("responses", "two", "second result")
    parallel = {**first, "content": [*first["content"], extra["content"][-1]]}
    completed = {**results, "content": [*results["content"], *extra_results["content"]]}
    assert has_unresolved_tool_exchange([parallel, results])
    assert has_unresolved_tool_exchange([parallel, {**completed, "content": completed["content"][::-1]}])
    assert not has_unresolved_tool_exchange([parallel, completed])
    assert has_unresolved_tool_exchange([parallel, entry("results", "other-scope", completed["content"])])
    assert has_unresolved_tool_exchange([parallel, results, extra_results])  # One native results entry required.
    assert has_unresolved_tool_exchange([results])


def test_raw_responses_parallel_batch_can_include_commentary_between_calls():
    reasoning, first, first_result = _tool_step("raw_responses", "one", "first observation")
    _, second, second_result = _tool_step("raw_responses", "two", "second observation")
    commentary = {"type": "message", "role": "assistant", "phase": "commentary", "content": []}
    batch = [reasoning, first, commentary, second, first_result, second_result]
    user = _user("Inspect both services")
    decision = RebaseDecision("rebase_working", "warm_reclaim", keep_recent_tool_turns=1)
    assert not has_unresolved_tool_exchange([user, *batch])
    assert build_rebased_context([], EMPTY, decision=decision, live_messages=[user, *batch]) == [user, *batch]


def test_gemini_thought_only_entry_is_not_a_final_answer():
    user = {"role": "user", "parts": [{"text": "Debug this"}]}
    thought = {"role": "model", "parts": [{"thought": True, "text": "Inspect the log"}]}
    step = _tool_step("gemini", "live", "x" * 20_000)
    live = [user, thought, *step]
    assert compose_context(live).reclaimable_tokens == 0
    decision = RebaseDecision("rebase_working", "warm_reclaim", keep_recent_tool_turns=1)
    assert build_rebased_context([], EMPTY, decision=decision, live_messages=live) == live


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_emergency_brake_only_removes_earlier_complete_steps_of_open_turn(provider):
    old = [*_tool_step(provider, "old", "previous turn body"), _assistant("Previous final")]
    first = _tool_step(provider, "big", "x" * 40_000)
    second = _tool_step(provider, "second", "observation")
    third = _tool_step(provider, "third", "latest observation")
    live = [SYSTEM, _user("Previous task"), *old, _user("Current task"), *first, *second, *third]
    result = truncate_runaway_turn(live, model_context_limit=8_000)
    assert result.messages == [SYSTEM, _user("Previous task"), *old, _user("Current task"), *second, *third]
    assert result.dropped_steps == 1
    assert result.saved_tokens >= 10_000 and not result.still_over_limit
    assert not has_unresolved_tool_exchange(result.messages)
    if provider == "responses":
        assert for_responses(provider_messages(result.messages), "scope")
    elif provider == "anthropic":
        assert replayable_native_indices(result.messages[-4:], "model") == {0, 1, 2, 3}
    protected = truncate_runaway_turn([_user("Current"), *first, *third], model_context_limit=8_000)
    assert protected.still_over_limit and protected.dropped_steps == 0
    closed = truncate_runaway_turn([*live, _assistant("Final")], model_context_limit=8_000)
    assert closed.dropped_steps == 0
    not_yet = truncate_runaway_turn(live[:-1], model_context_limit=8_000)
    assert not_yet.dropped_steps == 0 and not_yet.still_over_limit


def test_dialogue_tail_is_verbatim_and_hard_capped_at_32():
    turns = [_turn(f"  User {i}\n", f"Answer {i}\n") for i in range(50)]
    policy = replace(POLICY, dialogue_max_turns=100)
    assert select_dialogue_split(turns, policy) == 18
    rebuilt = build_rebased_context(turns, EMPTY, policy)
    assert len(rebuilt) == 64 and rebuilt[0]["content"] == turns[18]["user"]
    assert rebuilt[-1]["content"] == turns[-1]["assistant_final"]
    assert select_dialogue_split(turns, replace(policy, dialogue_budget_tokens=20)) == 49
    assert not build_rebased_context([_turn("x" * 52_000, "Answer")], EMPTY)
    assert build_rebased_context([_turn("TOOL RESULT (example): user quote", "Reply")], EMPTY)[0] == (
        _user("TOOL RESULT (example): user quote")
    )


def test_continuity_limits_and_archive_note():
    cards = tuple(ContinuityChapter(i, i, i, f"Title {i}", "x" * 240) for i in range(1, 6))
    memory = SessionMemorySnapshot(WorkingState("Find root cause"), cards, total_archived_chapters=4)
    rebuilt = build_rebased_context([], memory, replace(POLICY, max_continuity_chapters=10))
    assert "Find root cause" in rebuilt[0]["content"]
    assert rebuilt[1]["content"].count("Chapter ") == 3
    assert "Older chapters archived: 6." in rebuilt[1]["content"]
    small = replace(POLICY, continuity_budget_tokens=110)
    message = build_rebased_context([], memory, small)[1]
    assert "Title 5" in message["content"] and "Title 4" not in message["content"]
    assert "Older chapters archived: 8." in message["content"]
    assert message_tokens(message) <= small.continuity_budget_tokens


def test_fifty_approval_micro_turns_do_not_evict_constraints_objective_or_pending_items():
    initial = [_turn("Diagnose the idle lag. Never write to the primary database.",
                     "The probe passed. Still need to verify the failover timing.")]
    first = consolidate_session_memory(EMPTY, initial, 0)
    turns = [*initial, *[_turn("Approved.", "applied.") for _ in range(50)]]
    split = select_dialogue_split(turns)
    snapshot = consolidate_session_memory(first, turns, split)
    state = snapshot.working_state
    assert state.covered_through_turn == 51
    assert state.objective == "Diagnose the idle lag."
    assert state.active_constraints == ("Never write to the primary database.",)
    assert state.unfinished_work == ("Still need to verify the failover timing.",)
    assert state.current_decisions == ("The probe passed.",)
    assert len(snapshot.chapters) == 1 and snapshot.chapters[0].end_turn == split == 19


@pytest.mark.parametrize(("before", "after", "old_value", "new_value"), [
    ("Decision: 8/1.", "Actually, use 16/2 instead.", "8/1", "16/2"),
    ("Use 8 workers, 1 reviewer.", "Use 16 workers and 2 reviewers.", "8 workers", "16 workers"),
    ("Set pool size to 8.", "Change pool size from 8 to 16.", "to 8", "to 16"),
    ("Decision: 8/1.", "8/1 → 16/2.", "8/1", "16/2"),
])
def test_current_state_supersedes_decisions_but_chapters_are_write_once(before, after, old_value, new_value):
    first = [_turn(before, "Approved.")]
    existing = consolidate_session_memory(EMPTY, first, 1)
    current = consolidate_session_memory(existing, [*first, _turn(after, "Applied.")], 2)
    assert old_value not in current.working_state.render_prompt_block()
    assert new_value in current.working_state.render_prompt_block()
    assert current.chapters[0] is existing.chapters[0]
    assert old_value in current.chapters[0].render_prompt_block()
    assert current.chapters[1].start_turn == current.chapters[1].end_turn == 2


def test_completed_item_leaves_current_unfinished_work():
    initial = [_turn("Track the regression tests.", "Still need to run the regression tests.")]
    first = consolidate_session_memory(EMPTY, initial, 1)
    second = consolidate_session_memory(first, [*initial, _turn("Continue.", "The regression tests passed.")], 1)
    assert not second.working_state.unfinished_work
    assert "regression tests passed" in second.working_state.render_prompt_block()


def _summary_result():
    return {"working_state": {"objective": "Refined objective", "active_constraints": [],
                              "current_decisions": ["Use the new layout."], "unfinished_work": []},
            "chapter": {"title": "Refined chapter", "summary": "Record of the overflow.",
                        "key_decisions": [], "key_outcomes": []}}


def test_stateless_summarizer_only_gets_new_evidence_and_cannot_drop_explicit_constraints():
    turns = [_turn("EARLY OBJECTIVE. Do not restart the queue.", "Approved."),
             _turn("Inspect the new layout.", "Still need to run the audit.")]
    existing = consolidate_session_memory(EMPTY, turns[:1], 1)
    requests = []

    def summarize(prompt):
        requests.append(json.loads(prompt.split("\n", 1)[1]))
        return json.dumps(_summary_result())

    snapshot = consolidate_session_memory(existing, turns, 2, summarize)
    assert len(requests) == 1
    assert requests[0]["new_overflow"] == [turns[1]]
    assert "EARLY OBJECTIVE" not in requests[0]["chapter_draft"]["summary"]
    assert snapshot.chapters[0] is existing.chapters[0]
    assert snapshot.chapters[1].title == "Refined chapter"
    assert snapshot.working_state.objective == "Refined objective"
    assert "Do not restart the queue." in snapshot.working_state.active_constraints
    assert "Still need to run the audit." in snapshot.working_state.unfinished_work
    assert consolidate_session_memory(snapshot, turns, 1, summarize) is snapshot
    assert len(requests) == 1


@pytest.mark.parametrize("invalid", [None, "", "not JSON", "```json\n{}\n```", '{"working_state": {}, "chapter": null}',
                                     RuntimeError("offline"), "duplicate_keys", "oversized", "wrong_type"])
def test_summarizer_failure_falls_back_deterministically(invalid):
    def summarize(_):
        if isinstance(invalid, Exception):
            raise invalid
        structured = _summary_result()
        if invalid == "oversized":
            structured["working_state"]["objective"] = "a" * 501
            return json.dumps(structured)
        if invalid == "wrong_type":
            structured["working_state"]["active_constraints"] = [1]
            return json.dumps(structured)
        if invalid == "duplicate_keys":
            return json.dumps(structured)[:-1] + ', "chapter": null}'
        return invalid

    turns = [_turn("Review rendering. Never change the source. Use 16/2.", "Still need to run the audit.")]
    result = consolidate_session_memory(EMPTY, turns, 1, summarize if invalid is not None else None)
    fallback = consolidate_session_memory(EMPTY, turns, 1)
    assert result.working_state.render_prompt_block() == fallback.working_state.render_prompt_block()
    assert result.chapters[0].render_prompt_block() == fallback.chapters[0].render_prompt_block()
    assert "Never change the source." in result.working_state.active_constraints
    assert "16/2" in result.working_state.render_prompt_block()
    assert result.working_state.unfinished_work


def test_missing_corrupt_and_per_chat_persistence_recovers(tmp_path):
    first, second = tmp_path / "chat-a" / "memory.json", tmp_path / "chat-b" / "memory.json"
    assert load_session_memory(first) == EMPTY
    first.parent.mkdir()
    for malformed in (b"{broken", b"\xff", b"[]", b'{"chapters":["broken"]}',
                      b'{"chapters":[],"working_state":{"covered_through_turn":9999}}',
                      b'{"chapters":[],"total_archived_chapters":"200"}'):
        first.write_bytes(malformed)
        assert load_session_memory(first) == EMPTY
    snapshot = consolidate_session_memory(EMPTY, [_turn("Check the queue.", "Probe passed.")], 1)
    save_session_memory(first, snapshot)
    assert load_session_memory(first) == snapshot
    assert load_session_memory(second) == EMPTY
    approvals = consolidate_session_memory(EMPTY, [_turn("ok", "applied.")], 0)
    save_session_memory(second, approvals)
    assert load_session_memory(second) == approvals
    assert load_session_memory(first) == snapshot


def test_atomic_write_exposes_only_complete_snapshots_and_cleans_temp_files(tmp_path, monkeypatch):
    path = tmp_path / "chat.json"
    old = SessionMemorySnapshot(WorkingState("Old"))
    new = SessionMemorySnapshot(WorkingState("New"))
    save_session_memory(path, old)
    original_replace = working_state.os.replace

    def broken_replace(source, target):
        assert source.parent == target.parent
        assert load_session_memory(source) == new
        assert load_session_memory(target) == old
        raise OSError("simulated replace failure")

    monkeypatch.setattr(working_state.os, "replace", broken_replace)
    with pytest.raises(OSError, match="simulated"):
        save_session_memory(path, new)
    assert load_session_memory(path) == old
    assert list(tmp_path.iterdir()) == [path]
    monkeypatch.setattr(working_state.os, "replace", original_replace)
    save_session_memory(path, new)
    assert load_session_memory(path) == new
    assert list(tmp_path.iterdir()) == [path]
