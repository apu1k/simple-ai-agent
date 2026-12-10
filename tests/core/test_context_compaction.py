"""
tests/core/test_context_compaction.py

Coverage for context compaction and in-turn protection in the agent loop.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from core.agent import Agent
from core.context_compaction import (
    COMPACTION_SUMMARY_HEADER,
    COMPACTION_SUMMARY_KEY,
    CONTEXT_COMPACTION_PREFIX,
    INTERNAL_USER_KEY,
    SUMMARY_SECTIONS,
    TOOL_RESULT_SUMMARY_KEY,
    CompactionSettings,
    compact_history,
    estimate_tokens,
    find_cut_index,
    is_user_input,
    mask_tool_results,
    plan_compaction,
    provider_messages,
    tool_result_summary,
    usage_input_tokens,
)
from core.tool_registry import ToolRegistry, ToolSpec
from llm.anthropic_transcript import NATIVE_KEY, replayable_native_indices
from llm.base import LLMResponse, NativeToolCall
from llm.responses_transcript import (
    RESULT_OVERRIDES_KEY,
    RESULT_STATUSES_KEY,
    SEQUENCE_KEY,
    entry,
    for_responses,
)

BIG = "x" * 4_000  # ~1,000 estimated tokens
SUMMARY = 'TOOL RESULT: read_file path="notes.txt" (returned)'
BATCH_SUMMARY = 'TOOL RESULT (batch):\nread_file path="notes.txt" (returned)'

SETTINGS = CompactionSettings(
    trigger_tokens=2_000,
    keep_recent_turns=1,
    min_result_chars=1_000,
    min_savings_tokens=500,
)


def _turn(text: str, tool: str = "read_file", body: str = BIG) -> list[dict]:
    return [
        {"role": "user", "content": text},
        {"role": "assistant", "content": f"NATIVE TOOL CALL REQUEST:\n- name={tool}"},
        {"role": "user", "content": f"TOOL RESULT ({tool}): {body}",
         TOOL_RESULT_SUMMARY_KEY: BATCH_SUMMARY if tool == "batch" else SUMMARY},
        {"role": "assistant", "content": f"answer to {text}"},
    ]


def _history() -> list[dict]:
    return [
        {"role": "system", "content": "sys"},
        *_turn("first"),
        *_turn("second", tool="batch"),
        *_turn("third"),
    ]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_is_user_input_ignores_runtime_injected_messages():
    assert is_user_input({"role": "user", "content": "hello"})
    assert is_user_input({"role": "user", "content": "TOOL RESULT (ls): ..."})
    assert not is_user_input(_turn("fixture")[2])
    for text in ("IMPORTANT: You are on step", "Your previous response was empty.", "RECOVERY NOTICE"):
        assert is_user_input({"role": "user", "content": text})
        assert not is_user_input({"role": "user", "content": text, INTERNAL_USER_KEY: True})
    assert not is_user_input({"role": "assistant", "content": "hello"})
    assert not is_user_input({"role": "user", "content": [{"type": "text", "text": "x"}]})


def test_find_cut_index_keeps_recent_user_turns():
    messages = _history()
    assert find_cut_index(messages, 1) == 9  # start of "third"
    assert find_cut_index(messages, 2) == 5  # start of "second"
    assert find_cut_index(messages, 3) == 1
    assert find_cut_index(messages, 4) == 0  # not enough turns: compact nothing
    assert find_cut_index(messages, 0) == len(messages)


def test_mask_tool_results_masks_only_old_large_results_and_keeps_structure():
    messages = _history()
    original = [dict(m) for m in messages]
    result = mask_tool_results(messages, end=9, min_result_chars=1_000)

    assert messages == original  # input untouched
    assert result.masked_count == 2
    assert len(result.messages) == len(messages)
    assert [m["role"] for m in result.messages] == [m["role"] for m in messages]

    first, second, third = (result.messages[i]["content"] for i in (3, 7, 11))
    assert first == SUMMARY
    assert second == BATCH_SUMMARY
    assert third == messages[11]["content"]  # recent turn untouched
    assert result.saved_chars > 7_000


def test_mask_tool_results_skips_small_results_and_is_idempotent():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "user", "content": "TOOL RESULT (pwd): C:\\data",
         TOOL_RESULT_SUMMARY_KEY: "TOOL RESULT: pwd (returned)"},
        _turn("fixture")[2],
    ]
    once = mask_tool_results(messages, end=3, min_result_chars=1_000)
    assert once.masked_count == 1
    assert once.messages[1] is messages[1]

    twice = mask_tool_results(once.messages, end=3, min_result_chars=50)
    assert twice.masked_count == 0
    assert twice.messages == once.messages


def test_user_pasted_tool_output_and_ambiguous_legacy_results_are_not_rewritten():
    pasted = {"role": "user", "content": f"TOOL RESULT (read_file): {BIG}"}
    messages = [pasted, *_history()]
    result = plan_compaction(messages, SETTINGS, force=True)
    assert result is not None and result.messages[0] is pasted


def test_tool_summaries_keep_only_allowlisted_targets_and_do_not_claim_effects():
    assert tool_result_summary("propose_file_edit", {
        "path": "notes.txt", "edits": [{"replace": "secret content"}],
    }, "success") == 'propose_file_edit path="notes.txt" (returned)'
    assert tool_result_summary("run_shell_command", {"args": ["secret"]}, "failed") == (
        "run_shell_command (failed)"
    )
    assert tool_result_summary("delete_path", {"path": "notes.txt"}, "skipped") == (
        'delete_path path="notes.txt" (skipped)'
    )


def test_mask_tool_results_handles_chat_completions_tool_messages():
    tool_calls = [{"id": "call_1", "type": "function",
                   "function": {"name": "read_file", "arguments": "{}"}}]
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": tool_calls},
        {"role": "tool", "tool_call_id": "call_1", "name": "read_file", "content": BIG},
    ]
    result = mask_tool_results(messages, end=3, min_result_chars=1_000)

    masked = result.messages[2]
    assert masked["content"] == "read_file (result)"
    assert masked["tool_call_id"] == "call_1" and masked["name"] == "read_file"
    assert result.messages[1] == messages[1]


def test_responses_compaction_matches_call_ids_and_only_replaces_eligible_bodies():
    calls = {**entry("output", "scope", [
        {"type": "reasoning", "encrypted_content": "opaque"},
        {"type": "function_call", "call_id": "read", "name": "read_file", "arguments": '{"path":"notes.txt"}'},
        {"type": "function_call", "call_id": "edit", "name": "propose_file_edit", "arguments": '{"path":"p.py"}'},
        {"type": "function_call", "call_id": "small", "name": "pwd", "arguments": "{}"},
    ]), SEQUENCE_KEY: 1}
    result = {**entry("results", "scope", [
        {"type": "function_call_output", "call_id": "read", "output": BIG},
        {"type": "function_call_output", "call_id": "edit", "output": BIG},
        {"type": "function_call_output", "call_id": "small", "output": "./"},
    ]), SEQUENCE_KEY: 2, RESULT_STATUSES_KEY: {"read": "success", "edit": "skipped"}}

    masked = mask_tool_results([calls, result], end=2, min_result_chars=1_000)
    assert masked.masked_count == 2 and masked.saved_chars > 7_000
    assert masked.messages[0] is calls and masked.messages[1]["content"] is result["content"]
    replayed = for_responses(provider_messages(masked.messages), "scope")
    assert replayed[:-3] == calls["content"]
    assert replayed[-3:] == [
        {**result["content"][0], "output": 'read_file path="notes.txt" (returned)'},
        {**result["content"][1], "output": 'propose_file_edit path="p.py" (skipped)'},
        result["content"][2],
    ]
    assert RESULT_OVERRIDES_KEY not in result and result["content"][0]["output"] == BIG
    assert mask_tool_results(masked.messages, end=2, min_result_chars=1).masked_count == 0
    unpaired = {**result, "content": result["content"][:-1]}
    assert mask_tool_results([calls, unpaired], end=2, min_result_chars=1).masked_count == 0


def test_plan_compaction_respects_trigger_and_min_savings():
    messages = _history()
    assert estimate_tokens(messages) > SETTINGS.trigger_tokens

    planned = plan_compaction(messages, SETTINGS)
    assert planned is not None and planned.masked_count == 2

    high_trigger = CompactionSettings(trigger_tokens=10_000, keep_recent_turns=1,
                                      min_result_chars=1_000, min_savings_tokens=500)
    assert plan_compaction(messages, high_trigger) is None
    # Provider-reported size (includes tool schemas) can trigger compaction too.
    assert plan_compaction(messages, high_trigger, reported_tokens=50_000) is not None

    greedy = CompactionSettings(trigger_tokens=2_000, keep_recent_turns=1,
                                min_result_chars=1_000, min_savings_tokens=50_000)
    assert plan_compaction(messages, greedy) is None


def test_plan_compaction_force_ignores_trigger_and_min_savings_but_keeps_recent_turns():
    messages = _history()
    strict = CompactionSettings(trigger_tokens=10_000_000, keep_recent_turns=1,
                                min_result_chars=1_000, min_savings_tokens=10_000_000)
    assert plan_compaction(messages, strict) is None

    forced = plan_compaction(messages, strict, force=True)
    assert forced is not None and forced.masked_count == 2
    assert forced.messages[11] is messages[11]  # last turn kept

    # Nothing left to elide: force still reports no compaction.
    assert plan_compaction(forced.messages, strict, force=True) is None
    assert plan_compaction(messages[:5], strict, force=True) is None  # only one turn


def test_usage_input_tokens_supports_provider_shapes():
    anthropic = SimpleNamespace(input_tokens=10, cache_read_input_tokens=1_000,
                                cache_creation_input_tokens=50, output_tokens=5)
    assert usage_input_tokens(anthropic) == 1_060
    assert usage_input_tokens(SimpleNamespace(input_tokens=10, cache_read_input_tokens=None,
                                              cache_creation_input_tokens=None)) == 10
    assert usage_input_tokens({"prompt_tokens": 42, "completion_tokens": 1}) == 42
    assert usage_input_tokens(SimpleNamespace(input_tokens=77, output_tokens=3)) == 77
    assert usage_input_tokens(None) is None
    assert usage_input_tokens(object()) is None


# ---------------------------------------------------------------------------
# Agent integration
# ---------------------------------------------------------------------------


@dataclass
class _ModelConfig:
    provider_key: str = "test"
    provider_label: str = "test"
    model: str = "fake-model"
    api_type: str = "chat_completions"


@dataclass
class _State:
    cwd: str = "."
    model_config: _ModelConfig = field(default_factory=_ModelConfig)


class _RecordingLLM:
    supports_native_tools = False

    def __init__(self) -> None:
        self.requests: list[list[dict]] = []
        self.last_usage: object | None = None

    def chat(self, messages, tools=None, tool_choice=None):
        self.requests.append([dict(m) for m in messages])
        return "done"


def _agent(llm: _RecordingLLM, settings: CompactionSettings | None, tool_log: list[str]) -> Agent:
    agent = Agent(
        system_prompt="sys", state=_State(), llm=llm,  # type: ignore[arg-type]
        tool_registry=ToolRegistry(), compaction_settings=settings,
        on_tool=tool_log.append,
    )
    agent.messages.extend(_history()[1:])
    return agent


def test_agent_compacts_between_turns_before_the_request():
    llm, log = _RecordingLLM(), []
    agent = _agent(llm, SETTINGS, log)
    messages_ref = agent.messages

    assert agent.step("fourth") == "done"

    assert agent.messages is messages_ref  # mutated in place
    sent = llm.requests[0]
    tool_results = [m["content"] for m in sent if str(m["content"]).startswith("TOOL RESULT")]
    # keep_recent_turns=1 counted before "fourth" is appended: "third" survives.
    assert tool_results[:2] == [SUMMARY, BATCH_SUMMARY]
    assert tool_results[-1] == f"TOOL RESULT (read_file): {BIG}"
    assert all(TOOL_RESULT_SUMMARY_KEY not in m and INTERNAL_USER_KEY not in m for m in sent)
    assert any(line.startswith(CONTEXT_COMPACTION_PREFIX) for line in log)


def test_agent_manual_compaction_works_when_automatic_compaction_is_disabled():
    llm, log = _RecordingLLM(), []
    agent = _agent(llm, None, log)
    agent.messages.extend(_turn("fourth"))
    assert agent.compact_context() is None

    result = agent.compact_context(force=True)
    # Config defaults keep the last 3 turns: only "first" is elided.
    assert result is not None and result.masked_count == 1
    assert agent.messages[3]["content"] == SUMMARY
    assert agent.messages[7]["content"] == f"TOOL RESULT (batch): {BIG}"
    assert sum(line.startswith(CONTEXT_COMPACTION_PREFIX) for line in log) == 1
    assert agent.compact_context(force=True) is None


def test_agent_compaction_can_be_disabled():
    llm, log = _RecordingLLM(), []
    agent = _agent(llm, None, log)
    agent.step("fourth")
    assert not any(m["content"] in (SUMMARY, BATCH_SUMMARY) for m in agent.messages)
    assert not any(line.startswith("CONTEXT COMPACTION:") for line in log)


def test_agent_does_not_retrigger_on_stale_provider_usage():
    llm, log = _RecordingLLM(), []
    settings = CompactionSettings(trigger_tokens=100_000, keep_recent_turns=1,
                                  min_result_chars=1_000, min_savings_tokens=500)
    agent = _agent(llm, settings, log)
    stale = SimpleNamespace(input_tokens=150_000)
    llm.last_usage = stale  # the fake never refreshes usage

    agent.step("fourth")
    assert sum(line.startswith("CONTEXT COMPACTION:") for line in log) == 1

    # "third" is now old, but the only large-context signal is the same
    # pre-compaction usage object; the local estimate is below the trigger.
    agent.step("fifth")
    assert sum(line.startswith("CONTEXT COMPACTION:") for line in log) == 1


def test_agent_reset_clears_compaction_usage_marker():
    llm, log = _RecordingLLM(), []
    agent = _agent(llm, SETTINGS, log)
    agent._compacted_usage = object()
    agent.reset("sys")
    assert agent._compacted_usage is None


LAYER1 = replace(SETTINGS, layer1_trigger_tokens=500, layer1_min_turns=3, max_summary_chars=900)


def _large_history() -> list[dict]:
    messages = _history()
    messages[1]["content"] = "Keep results offline.\nAPI_KEY=credential-fixture\n" + "a" * 1_000
    messages[4]["content"] = "Reviewed notes. " + "b" * 1_000
    messages[8]["content"] = "Still need a review. " + "c" * 1_000
    return messages


class _SummaryLLM(_RecordingLLM):
    def __init__(self):
        super().__init__()
        self.summary_inputs = []
        self.invalid = None

    def chat(self, messages, tools=None, tool_choice=None):
        if not messages[0]["content"].startswith("Build a compact conversation checkpoint"):
            return super().chat(messages, tools, tool_choice)
        assert tools is None and tool_choice is None
        source = json.loads(messages[1]["content"])
        self.summary_inputs.append(source)
        if isinstance(self.invalid, Exception):
            raise self.invalid
        if self.invalid is not None:
            return self.invalid
        ids = {heading: [] for heading in SUMMARY_SECTIONS}
        for key, value in source["evidence"].items():
            for i, label in enumerate(("User:", "Tool record:", "Assistant (reported):", "File reference:")):
                if value.startswith(label) and not ids[SUMMARY_SECTIONS[i]]:
                    ids[SUMMARY_SECTIONS[i]].append(int(key))
        return LLMResponse(content=json.dumps(ids))


def test_layer1_runs_after_masking_and_sends_only_bounded_safe_evidence():
    llm, log = _SummaryLLM(), []
    agent = _agent(llm, LAYER1, log)
    agent.messages[:] = _large_history()
    agent.messages[5]["content"] = "Keep results offline.\nAPI_KEY=credential-fixture\n" + "a" * 1_000
    before = list(agent.messages)
    callbacks: list[list[dict]] = []
    agent.on_compaction = callbacks.append

    assert agent.step("new user request") == "done"

    assert len(llm.summary_inputs) == len(llm.requests) == len(callbacks) == 1
    evidence = repr(llm.summary_inputs[0])
    assert "Keep results offline" in evidence and "credential-fixture" not in evidence
    assert BIG not in evidence and "third" not in evidence and "new user request" not in evidence
    assert agent.messages[0] is before[0] and agent.messages[2:6] == before[-4:]
    assert agent.messages[1][COMPACTION_SUMMARY_KEY] and agent.messages[1][INTERNAL_USER_KEY]
    assert not is_user_input(agent.messages[1])
    sent = llm.requests[0][1]
    assert set(sent) == {"role", "content"}
    assert sent["content"].startswith(COMPACTION_SUMMARY_HEADER)
    assert len(sent["content"]) <= LAYER1.max_summary_chars
    assert all(heading in sent["content"] for heading in SUMMARY_SECTIONS)
    assert any("Layer 0" in text and "Layer 1 summarized 8 messages" in text for text in log)


@pytest.mark.parametrize("bad_output", ["", "not a JSON checkpoint", '{"invented result": [1]}', RuntimeError("private error")])
def test_layer1_falls_back_and_keeps_constraints_and_tool_facts(bad_output):
    llm, log = _SummaryLLM(), []
    llm.invalid = bad_output
    agent = _agent(llm, LAYER1, log)
    agent.messages[:] = _large_history()
    result = agent.compact_context()
    assert result is not None and result.layer == 1 and result.used_fallback
    assert result.summarized_messages == 8 and result.saved_tokens > 0
    summary = result.messages[1]["content"]
    assert "Keep results offline" in summary and "credential-fixture" not in summary
    assert "read_file" in summary and "notes.txt" in summary and "returned" in summary
    assert "Assistant (reported)" in summary and "private error" not in str(log)
    assert "deterministic fallback" in log[0]


def test_layer1_uses_post_mask_size_and_requires_enough_turns():
    messages = _large_history()
    assert estimate_tokens(messages) > 2_900
    small = compact_history(messages, replace(LAYER1, layer1_trigger_tokens=2_900))
    too_few = compact_history(messages, replace(LAYER1, layer1_min_turns=4))
    assert small is not None and small.layer == 0
    assert too_few is not None and too_few.layer == 0


def test_manual_summary_rolls_previous_checkpoint_forward_even_if_model_omits_it():
    llm = _SummaryLLM()
    agent = _agent(llm, replace(SETTINGS, max_summary_chars=800), [])
    agent.messages[:] = [{"role": "system", "content": "sys"},
                        {"role": "user", "content": "Never write to the source. " + "x" * 1_500},
                        {"role": "assistant", "content": "Read-only approach."},
                        {"role": "user", "content": "Leave an audit trail. " + "y" * 1_500},
                        {"role": "assistant", "content": "Audit pending."}]
    first = agent.compact_context(force=True)
    assert first is not None and first.layer == 1 and not first.used_fallback and first.masked_count == 0
    assert "Never write to the source" in first.messages[1]["content"]
    assert agent.compact_context(force=True) is None  # no older turns besides the checkpoint
    agent.messages.extend(_turn("current"))

    second = agent.compact_context(force=True)

    assert second is not None and second.layer == 1 and not second.used_fallback
    pinned = llm.summary_inputs[-1]["pinned"]
    assert "Never write to the source" in repr(pinned)
    summary = second.messages[1]["content"]
    assert "Never write to the source" in summary and "Leave an audit trail" in summary
    assert sum(bool(m.get(COMPACTION_SUMMARY_KEY)) for m in second.messages) == 1


def test_layer1_skips_response_replay_but_applies_layer0():
    results = entry("results", "scope", [{"type": "function_call_output", "call_id": "call", "output": BIG}])
    messages = [
        {"role": "user", "content": "first", SEQUENCE_KEY: 1},
        {**entry("output", "scope", [{"type": "function_call", "call_id": "call", "name": "ls"}]), SEQUENCE_KEY: 2},
        {**results, SEQUENCE_KEY: 3},
        {"role": "user", "content": BIG, SEQUENCE_KEY: 4},
    ]
    result = compact_history(messages, LAYER1, force=True)
    assert result is not None and result.layer == 0 and result.masked_count == 1
    assert [m[SEQUENCE_KEY] for m in result.messages] == [1, 2, 3, 4]
    assert result.messages[2]["content"] is results["content"]
    assert for_responses(provider_messages(result.messages), "scope")[2]["output"] == "ls (result)"
    assert compact_history(result.messages, LAYER1, force=True) is None


@pytest.mark.parametrize("api_type", ["chat_completions", "anthropic_messages"])
def test_mid_turn_masks_earlier_batches_and_preserves_latest_native_pair(api_type):
    class NativeClient(_RecordingLLM):
        supports_native_tools = True
        supports_native_tool_outputs = api_type == "anthropic_messages"

        def chat(self, messages, tools=None, tool_choice=None):
            super().chat(messages, tools, tool_choice)
            batch = len(self.requests)
            if batch == 1 or (batch == 2 and api_type == "chat_completions"):
                return self.call(batch)
            return "done"

        def call(self, number):
            self.call_id = f"call-{number}"
            return LLMResponse(None, [NativeToolCall(
                self.call_id, "read_file", {"path": str(number)}, {"thought_signature": self.call_id},
            )])

        def transcript_tool_call_message(self):
            return {"role": "assistant", NATIVE_KEY: "fake-model", "content": [
                {"type": "thinking", "signature": self.call_id},
                {"type": "tool_use", "id": self.call_id, "name": "read_file", "input": {"path": self.call_id}},
            ]}

        def transcript_tool_result_message(self, outputs):
            [output] = outputs
            return {"role": "user", NATIVE_KEY: "fake-model", "content": [
                {"type": "tool_result", "tool_use_id": output.call_id, "content": output.output},
            ]}

        def submit_tool_outputs(self, outputs):
            assert [o.output for o in outputs] == [BIG]
            return self.call(2)

    llm = NativeClient()
    llm.api_type = api_type
    log: list[str] = []
    agent = _agent(llm, replace(SETTINGS, trigger_tokens=1_800), log)
    agent.messages[:] = agent.messages[:1]
    agent.state.model_config.api_type = api_type  # type: ignore[assignment]
    agent.registry.register(ToolSpec("read_file", lambda path: BIG, "fixture tool", {}))

    assert agent.step("Inspect the files") == "done"

    assert sum(text.startswith(CONTEXT_COMPACTION_PREFIX) for text in log) == 1
    assert agent._pending_native_tool_calls is None
    # The next model request sees the masked first batch and the second intact.
    first_call, first_result, latest_call, latest_result = llm.requests[-1][-4:]
    if api_type == "chat_completions":
        assert first_call["tool_calls"][0]["id"] == first_result["tool_call_id"] == "call-1"
        assert latest_call["tool_calls"][0]["id"] == latest_result["tool_call_id"] == "call-2"
        assert latest_call["tool_calls"][0]["extra_content"] == {"thought_signature": "call-2"}
        assert "returned" in first_result["content"] and latest_result["content"] == BIG
    else:
        assert replayable_native_indices(llm.requests[-1][-4:], "fake-model") == {0, 1, 2, 3}
        assert first_call["content"][0]["signature"] == "call-1"
        assert latest_call["content"][0]["signature"] == "call-2"
        assert "returned" in first_result["content"][0]["content"]
        assert latest_result["content"][0]["content"] == BIG


@pytest.mark.parametrize("max_steps", [7, 32])
def test_checkpoint_reminder_precedes_the_unchanged_final_notice(monkeypatch, max_steps):
    monkeypatch.setattr("core.agent.MAX_STEPS", max_steps)

    class LoopClient(_RecordingLLM):
        def chat(self, messages, tools=None, tool_choice=None):
            super().chat(messages, tools, tool_choice)
            if len(self.requests) == max_steps:
                return "done"
            return '{"action":"read_file","input":{}}'

    llm = LoopClient()
    agent = _agent(llm, None, [])
    agent.registry.register(ToolSpec("read_file", lambda: "result", "fixture tool", {}))
    assert agent.step("Inspect the files") == "done"
    gentle = [i for i, request in enumerate(llm.requests, 1)
              if any(m["content"].startswith("CHECKPOINT REMINDER") for m in request)]
    strict = [i for i, request in enumerate(llm.requests, 1)
              if any(m["content"].startswith("IMPORTANT: You are on step") for m in request)]
    assert gentle == (list(range(max_steps - 4, max_steps + 1)) if max_steps >= 8 else [])
    if gentle:
        assert "4 steps remain" in llm.requests[gentle[0] - 1][-1]["content"]
    assert strict == [max_steps - 1, max_steps]
    assert all(m[INTERNAL_USER_KEY] for m in agent.messages if m["content"].startswith((
        "IMPORTANT: You are on step", "CHECKPOINT REMINDER",
    )))


def test_layer1_removes_complete_anthropic_turn_without_copying_native_payloads():
    def batch(call_id):
        return [
            {"role": "assistant", NATIVE_KEY: "fake-model", "content": [
                {"type": "thinking", "signature": "private-signature"},
                {"type": "tool_use", "id": call_id, "name": "read_file",
                 "input": {"path": "notes.txt", "unused": "private-argument"}},
            ]},
            {"role": "user", NATIVE_KEY: "fake-model", "content": [
                {"type": "tool_result", "tool_use_id": call_id, "content": "private-output"},
            ]},
        ]

    protected = [{"role": "user", "content": "Latest question"}, *batch("latest")]
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "Preserve the source. " + BIG},
        *batch("older"),
        {"role": "assistant", "content": "Done reading."},
        *protected,
    ]

    result = compact_history(messages, LAYER1, force=True)

    assert result is not None and result.layer == 1 and result.used_fallback
    assert result.messages[2:] == protected
    assert replayable_native_indices(result.messages, "fake-model") == {3, 4}
    summary = result.messages[1]["content"]
    assert 'read_file path="notes.txt" (returned)' in summary
    assert "private-" not in summary


def test_responses_local_replay_mid_turn_only_overrides_preceding_results():
    class ReplayClient(_RecordingLLM):
        api_type = "responses"
        supports_native_tools = True
        uses_local_replay = True
        replay_scope = "scope"

        def chat_replay(self, messages, *, tools, tool_choice, on_output):
            self.requests.append(for_responses(messages, self.replay_scope))
            batch = len(self.requests)
            if batch == 3:
                on_output(entry("output", self.replay_scope, []))
                return "done"
            call_id = f"call-{batch}"
            on_output(entry("output", self.replay_scope, [{
                "type": "function_call", "call_id": call_id, "name": "read_file", "arguments": "{}",
            }]))
            return LLMResponse(None, [NativeToolCall(call_id, "read_file", {})])

    llm = ReplayClient()
    agent = _agent(llm, replace(LAYER1, trigger_tokens=1_800), [])
    agent.state.model_config.api_type = "responses"  # type: ignore[assignment]
    agent.messages[:] = agent.messages[:1]
    staged: list[dict] = []
    masks: list[list[dict]] = []

    def stage(message: dict) -> int:
        staged.append(message)
        return len(staged)

    agent.on_transcript = stage
    agent.on_compaction = masks.append
    agent.registry.register(ToolSpec("read_file", lambda: BIG, "fixture tool", {}))
    assert agent.step("Inspect the files") == "done"
    assert len(masks) == 1
    sent_outputs = [item["output"] for item in llm.requests[-1] if item.get("type") == "function_call_output"]
    assert sent_outputs == ["read_file (returned)", BIG]
    assert [m[SEQUENCE_KEY] for m in agent.messages[1:]] == list(range(1, len(staged) + 1))
    assert all(RESULT_OVERRIDES_KEY not in m for m in staged)
    assert not llm.requests[0][0].get(COMPACTION_SUMMARY_KEY)
