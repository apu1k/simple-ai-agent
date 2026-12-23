"""Long-horizon worker tests without Hyper-V or external provider requests."""

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm.base import LLMResponse, NativeToolCall, NativeToolOutput
from llm.openai_responses import OpenAIResponsesClient
from llm.providers import ProviderConfig
from night_shifts.gate_c_agent import make_gate_c_session
from night_shifts.guest.worker_daemon import GuestWorkerHandler
from night_shifts.sandbox_compaction import (
    StallTracker,
    WorkingCheckpoint,
    collect_ground_truth,
    estimate_cost_usd,
    generate_semantic_checkpoint,
    is_quota_or_billing_error,
    read_usage,
)
from night_shifts.sandbox_policy import inspect_review_changes, validate_sandbox_policy

TASK = "  Preserve my task exactly.\n\nImplement the requested change.  "
NOTE = "  Operator instruction\nwith exact spacing.  "
HELLO = {"workspace": {"sources": [
    {"name": "code", "kind": "git", "access": "writable"},
    {"name": "reference", "kind": "folder", "access": "read-only"},
]}}


def checkpoint(epoch: int = 1, step: int = 8) -> WorkingCheckpoint:
    return WorkingCheckpoint(epoch, step, ["partial work"], ["Keep calc.py"], ["unit check passed"],
                             ["Tried a different interface"], "Continue calc.py", "old status", "old stat", [NOTE])


class FakeTransport:
    def __init__(self, events: list, *, fail_command: bool = False) -> None:
        self.events = events
        self.fail_command = fail_command
        self.calls = 0

    def request_json(self, message: dict, *, timeout_seconds: float) -> dict:
        assert timeout_seconds > 0
        args = message["args"]
        assert args["source"] == "code"
        if message["op"] == "run_command" and isinstance(args.get("argv"), list) and args["argv"][:1] == ["git"]:
            argv = args["argv"]
            if "status" in argv:
                self.events.append(("ground_truth", self.calls))
                return {"ok": True, "data": {"exit_code": 0, "stdout": " M calc.py\n"}}
            if "rev-parse" in argv:
                return {"ok": True, "data": {"exit_code": 0, "stdout": "0" * 40 + "\n"}}
            if "--stat" in argv:
                return {"ok": True, "data": {"exit_code": 0, "stdout": " calc.py | 1 +\n"}}
            return {"ok": True, "data": {"exit_code": 0, "stdout": "+fixed\n"}}
        self.calls += 1
        return {"ok": True, "data": {"stdout": f"raw-result-{self.calls:04d}",
                                     "exit_code": int(self.fail_command)}}


class ProviderError(Exception):
    def __init__(self, status: int, message: str, **fields: Any) -> None:
        super().__init__(message)
        self.status_code = status
        self.__dict__.update(fields)


class Worker:
    supports_native_tools = True
    supports_native_tool_outputs = True
    api_type = "responses"

    def __init__(self, events: list, *, finish_at: int = 9999, start_at: int = 0,
                 quota_at: int = -1, quota_on_summary: bool = False, tool: str = "read_file",
                 usage: dict | None = None, summary_usage: dict | None = None) -> None:
        self.events = events
        self.finish_at = finish_at
        self.step = start_at
        self.quota_at = quota_at
        self.quota_on_summary = quota_on_summary
        self.tool = tool
        self.usage = usage
        self.summary_usage = summary_usage
        self.last_usage = None
        self.pending_id: str | None = None
        self.thread = 0
        self.chat_prefixes: list[list[dict]] = []
        self.summaries: list[list[dict]] = []

    def reply(self) -> str | LLMResponse:
        self.step += 1
        self.last_usage = None
        if self.step == self.quota_at:
            raise ProviderError(429, "Too many requests", body={"error": {"code": "insufficient_quota"}})
        self.last_usage = self.usage
        if self.step == self.finish_at:
            return "Finished."
        self.pending_id = f"call{self.step}"
        args = {"path": f"file-{self.step:04d}.py"} if self.tool == "read_file" else {"command": "false"}
        return LLMResponse(f"raw-assistant-{self.step:04d}", [NativeToolCall(self.pending_id, self.tool,
                                                                            {"source": "code", **args})])

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             tool_choice: str | None = None) -> str | LLMResponse:
        if tools is None:
            # Real Responses API rejects continuing a thread that still has an unanswered tool call.
            assert self.pending_id is None
            self.events.append(("summary", self.step, self.thread))
            self.summaries.append(messages)
            self.last_usage = None
            if self.quota_on_summary:
                raise ProviderError(402, "No credits")
            self.last_usage = self.summary_usage
            return "```json\n" + json.dumps(checkpoint().to_dict()) + "\n```"
        assert tool_choice == "auto"
        assert self.pending_id is None
        self.events.append(("chat", self.step + 1, self.thread))
        self.chat_prefixes.append(messages)
        return self.reply()

    def submit_tool_outputs(self, outputs: list[NativeToolOutput]) -> str | LLMResponse:
        assert [out.call_id for out in outputs] == [self.pending_id]
        self.pending_id = None
        return self.reply()

    def reset_conversation(self) -> None:
        self.events.append(("reset", self.step, self.thread))
        self.pending_id = None
        self.thread += 1


def run_worker(worker: Worker, transport: FakeTransport, **kwargs: Any) -> dict:
    kwargs.setdefault("keep_recent_steps", 1)
    return make_gate_c_session(client=worker, task_prompt=TASK, compact_every_steps=8, **kwargs)(transport, HELLO)


def test_compaction_anchors_after_raw_turn_and_resets_with_exact_recent_window() -> None:
    events: list = []
    worker = Worker(events, finish_at=10)
    receipts = []
    raw_turns = []

    def on_turn(turn: dict) -> None:
        events.append(("raw", turn["step"]))
        raw_turns.append(turn)

    def on_checkpoint(payload: dict) -> None:
        events.append(("checkpoint", payload["step"]))
        receipts.append(json.loads(json.dumps(payload)))

    result = run_worker(worker, FakeTransport(events), on_turn=on_turn, on_epoch_checkpoint=on_checkpoint,
                        drain_steering_notes=lambda: [NOTE] if worker.step == 0 else [])
    assert result["status"] == "completed"
    start = events.index(("raw", 8))
    assert events[start:start + 7] == [("raw", 8), ("ground_truth", 8), ("reset", 8, 0),
                                      ("summary", 8, 1), ("reset", 8, 1), ("checkpoint", 8), ("chat", 9, 2)]
    assert [turn["step"] for turn in raw_turns] == list(range(1, 11))
    assert json.loads(raw_turns[7]["tool_outputs"][0]["output"])["stdout"] == "raw-result-0008"
    assert raw_turns[7]["tool_calls"][0]["arguments"]["path"] == "file-0008.py"
    assert "raw-result-0008" in json.dumps(worker.summaries[0])
    assert result["compaction_fallbacks"] == 0
    assert len(worker.chat_prefixes) == 2 and len(worker.summaries) == 1
    initial, fresh = worker.chat_prefixes
    assert fresh[:2] == initial
    assert fresh[1]["content"] == TASK + "\n\nOperator steering notes:\n" + NOTE
    assert fresh[2]["content"].startswith("<working_checkpoint>\n")
    assert len(fresh) == 5 and [m["role"] for m in fresh[3:]] == ["assistant", "user"]
    assert "file-0008.py" in fresh[3]["content"] and "raw-result-0008" in fresh[4]["content"]
    serialized = json.dumps(fresh)
    assert "raw-result-0007" not in serialized and "tool_call_id" not in serialized and "call8" not in serialized
    [saved] = receipts
    assert saved["epoch"] == saved["compactions"] == result["compactions"] == 1
    assert saved["working_checkpoint"] == result["last_checkpoint"]
    assert saved["working_checkpoint"]["git_status_short"].endswith(" M calc.py")
    assert saved["git_diff_stat"].endswith(" calc.py | 1 +")


@pytest.mark.parametrize("reject_summary", [False, True])
def test_responses_sdk_resets_before_and_after_summary_avoiding_open_tool_call(
    monkeypatch: pytest.MonkeyPatch, reject_summary: bool,
) -> None:
    client = OpenAIResponsesClient(ProviderConfig(
        key="fixture", label="Fixture", api_key="unused", base_url=None, api_type="responses",
        default_model="gpt-6.2-sol", supports_model_listing=False,
    ))
    requests = []
    open_calls: dict[str, str] = {}

    def request(**kwargs: Any) -> Any:
        requests.append(kwargs)
        prev = kwargs.get("previous_response_id")
        if prev in open_calls:
            inputs = kwargs.get("input") or []
            answered = {item.get("call_id") for item in inputs if isinstance(item, dict) and item.get("type") == "function_call_output"}
            if open_calls[prev] not in answered:
                raise ProviderError(400, f"No tool output found for function call {open_calls[prev]}")
        n = len(requests)
        if n <= 8:
            open_calls[f"r{n}"] = f"c{n}"
            return SimpleNamespace(id=f"r{n}", output=[SimpleNamespace(
                type="function_call", call_id=f"c{n}", name="read_file",
                arguments='{"source":"code","path":"calc.py"}',
            )])
        if n == 9 and reject_summary:
            raise ProviderError(400, "Provider rejected the summary request")
        return SimpleNamespace(id=f"r{n}", output=[], output_text=json.dumps(checkpoint().to_dict()) if n == 9 else "Done.")

    monkeypatch.setattr(client, "_client", SimpleNamespace(
        with_options=lambda **_: client._client, responses=SimpleNamespace(create=request),
    ))
    result = make_gate_c_session(client=client, task_prompt=TASK, compact_every_steps=8)(FakeTransport([]), HELLO)
    assert result["status"] == "completed" and len(requests) == 10
    summary, fresh = requests[-2:]
    assert "previous_response_id" not in summary and "tools" not in summary
    assert "raw-result-0008" in json.dumps(summary["input"])
    assert "previous_response_id" not in fresh
    assert fresh["input"][0]["content"] == TASK
    assert fresh["input"][1]["content"].startswith("<working_checkpoint>")
    expected = [] if reject_summary else checkpoint().verified_state
    assert result["last_checkpoint"]["verified_state"] == expected
    assert result["compaction_fallbacks"] == (1 if reject_summary else 0)


def test_terminal_text_turn_at_epoch_boundary_is_also_compacted() -> None:
    events: list = []
    worker = Worker(events, finish_at=8)
    result = run_worker(worker, FakeTransport(events), on_turn=lambda turn: events.append(("raw", turn["step"])))
    assert (result["status"], result["steps"], result["compactions"]) == ("completed", 8, 1)
    assert events[-5:] == [("raw", 8), ("ground_truth", 7), ("reset", 8, 0), ("summary", 8, 1), ("reset", 8, 1)]


def test_steering_injected_when_tool_continuation_is_pending_and_no_recent_turns() -> None:
    events: list = []
    worker = Worker(events, finish_at=9)
    result = run_worker(worker, FakeTransport(events), keep_recent_steps=0,
                        drain_steering_notes=lambda: [NOTE] if worker.step == 4 else [])
    assert result["status"] == "completed"
    assert len(worker.chat_prefixes) == 3
    assert NOTE not in worker.chat_prefixes[0][1]["content"]
    assert NOTE in worker.chat_prefixes[1][1]["content"]
    fresh = worker.chat_prefixes[2]
    assert len(fresh) == 3 and fresh[1]["content"].endswith(NOTE)


@pytest.mark.parametrize("stall_limit", [0, 3])
def test_resume_prefix_and_counters_start_from_checkpoint(stall_limit: int) -> None:
    previous = checkpoint(epoch=7, step=55)
    initial = {"epoch": 7, "step": 55, "working_checkpoint": previous.to_dict(), "compactions": 7,
               "tool_calls": 70, "estimated_cost_usd": 0.25, "total_tokens": 1500, "stalled_epochs": 2}
    events: list = []
    worker = Worker(events, start_at=55, finish_at=57)
    saved = []
    raw = []
    result = run_worker(worker, FakeTransport(events), initial_checkpoint=initial, on_epoch_checkpoint=saved.append,
                        on_turn=raw.append, max_stalled_epochs=stall_limit, max_steps=64)
    assert events[:2] == [("reset", 55, 0), ("chat", 56, 1)]
    assert worker.chat_prefixes[0][2]["content"] == previous.render_prompt_block()
    assert worker.chat_prefixes[0][1]["content"].endswith(NOTE)
    assert [turn["step"] for turn in raw] == ([56] if stall_limit else [56, 57])
    assert result["steps"] == (56 if stall_limit else 57) and result["tool_calls"] == 71
    assert result["total_tokens"] == 1500 and result["estimated_cost_usd"] == 0.25
    assert result["status"] == ("paused_stall" if stall_limit else "completed")
    assert saved[0]["epoch"] == 8 and saved[0]["stalled_epochs"] == 3


def test_paused_stall_after_three_epochs_and_callback_once_per_epoch() -> None:
    events: list = []
    saved = []
    result = run_worker(Worker(events), FakeTransport(events), on_epoch_checkpoint=saved.append)
    assert (result["status"], result["steps"], result["compactions"]) == ("paused_stall", 24, 3)
    assert [item["stalled_epochs"] for item in saved] == [1, 2, 3]
    assert [item["step"] for item in saved] == [8, 16, 24]


def test_semantic_compaction_can_exceed_legacy_ceiling() -> None:
    events: list = []
    result = run_worker(Worker(events), FakeTransport(events), max_stalled_epochs=0, max_steps=144)
    assert (result["status"], result["compactions"]) == ("max_steps_reached", 18)


@pytest.mark.parametrize("at_summary", [False, True])
def test_quota_pauses_without_retry_and_publishes_resumable_step(at_summary: bool) -> None:
    events: list = []
    saved = []
    worker = Worker(events, quota_on_summary=at_summary, quota_at=-1 if at_summary else 5)
    result = run_worker(worker, FakeTransport(events), on_epoch_checkpoint=saved.append)
    assert (result["status"], result["steps"], result["tool_calls"]) == (
        "paused_quota", 8 if at_summary else 4, 8 if at_summary else 4,
    )
    assert worker.step == (8 if at_summary else 5)
    resets = [event for event in events if event[0] == "reset"]
    assert resets == ([("reset", 8, 0)] if at_summary else [])
    [receipt] = saved
    assert receipt["step"] == result["steps"] and receipt["working_checkpoint"] == result["last_checkpoint"]


@pytest.mark.parametrize("on_summary", [False, True])
def test_paused_budget_counts_summary_and_blocks_further_tools(on_summary: bool) -> None:
    events: list = []
    saved = []
    usage = {"input_tokens": 10000, "output_tokens": 0}
    worker = Worker(events, usage=None if on_summary else usage, summary_usage=usage if on_summary else None)
    cost = estimate_cost_usd("gpt-6-luna", 10000, 0)
    result = run_worker(worker, FakeTransport(events), max_cost_usd=cost, model_name="gpt-6-luna",
                        on_epoch_checkpoint=saved.append)
    assert result["status"] == "paused_budget"
    assert result["estimated_cost_usd"] == cost
    assert result["total_tokens"] == 10000
    assert result["tool_calls"] == (8 if on_summary else 0)
    assert len(saved) == 1 and saved[0]["total_tokens"] == 10000


def test_resumed_budget_and_policy_budget_guard() -> None:
    events: list = []
    saved = []
    policy = validate_sandbox_policy({"max_cost_usd": 0.125})
    worker = Worker(events)
    result = run_worker(worker, FakeTransport(events), policy=policy, max_cost_usd=1.0, on_epoch_checkpoint=saved.append,
                        initial_checkpoint={"estimated_cost_usd": 0.125, "total_tokens": 19})
    assert result["status"] == "paused_budget" and not events
    assert saved[0]["estimated_cost_usd"] == 0.125 and saved[0]["total_tokens"] == 19


@pytest.mark.parametrize("value", [-0.01, 1000.001, True, float("nan"), float("inf"), "1"])
def test_invalid_policy_cost(value: Any) -> None:
    with pytest.raises(ValueError, match="max_cost_usd"):
        validate_sandbox_policy({"max_cost_usd": value})


@pytest.mark.parametrize(("usage", "expected"), [
    ({"prompt_tokens": 100, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 80}}, (100, 15, 80)),
    (SimpleNamespace(input_tokens=100, output_tokens=4, input_tokens_details=SimpleNamespace(cached_tokens=120)),
     (100, 4, 100)),
    ({"input_tokens": 10, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 40, "output_tokens": 2},
     (80, 2, 40)),
    (None, (0, 0, 0)),
])
def test_usage_formats(usage: Any, expected: tuple[int, int, int]) -> None:
    assert read_usage(SimpleNamespace(last_usage=usage)) == expected
    assert estimate_cost_usd("gpt-6.2-sol", 1000, 10, 750) < estimate_cost_usd("gpt-6.2-sol", 1000, 10)
    assert estimate_cost_usd("new-unknown", 1000, 100) >= estimate_cost_usd("claude-opus", 1000, 100)


@pytest.mark.parametrize(("error", "expected"), [
    (ProviderError(429, "retry in 2 seconds", code="rate_limit_exceeded"), False),
    (ProviderError(402, "payment required"), True),
    (ProviderError(429, "Too many requests", body={"error": {"type": "insufficient_quota"}}), True),
    (ProviderError(429, "Credit balance exhausted"), True),
    (ProviderError(400, "Your credit balance is too low"), True),
    (ProviderError(503, "Service unavailable"), False),
])
def test_quota_classifier(error: BaseException, expected: bool) -> None:
    assert is_quota_or_billing_error(error) is expected


def test_stall_tracker_progress_resets_and_identical_error_streak_can_trip() -> None:
    tracker = StallTracker()
    assert not tracker.update("a") and tracker.stalled_epochs == 1
    assert not tracker.update("a", meaningful_progress=True) and tracker.stalled_epochs == 0
    assert not tracker.update("b", "failure")
    assert not tracker.update("c", "failure")
    assert tracker.update("d", "failure")
    assert not tracker.update("d", "different failure", meaningful_progress=True)
    assert not tracker.update("") and tracker.stalled_epochs == 0


@pytest.mark.slow
@pytest.mark.integration
def test_ground_truth_with_real_guest_and_git(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "folder").mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    file = repo / "calc.py"
    file.write_text("initial\n", encoding="utf-8")
    git("add", "calc.py")
    git("-c", "user.name=Worker Test", "-c", "user.email=worker@example.test", "commit", "-m", "fixture")
    file.write_text("edited\n", encoding="utf-8")
    git("add", "calc.py")
    handler = GuestWorkerHandler({"sources": [
        {"name": "repo", "kind": "git", "access": "writable", "backing_path": str(repo)},
        {"name": "folder", "kind": "folder", "access": "writable", "backing_path": str(tmp_path / "folder")},
    ]})

    class LocalTransport:
        def request_json(self, message: dict, *, timeout_seconds: float) -> dict:
            return handler.handle(message)

    transport = LocalTransport()
    first = collect_ground_truth(transport, ["repo", "folder"])
    assert "M  calc.py" in first[0] and "unavailable" in first[0] and "calc.py" in first[1]
    assert len(first[2]) == 64
    assert first == collect_ground_truth(transport, ["folder", "repo"])
    file.write_text("change\n", encoding="utf-8")
    git("add", "calc.py")
    second = collect_ground_truth(transport, ["folder", "repo"])
    assert second[:2] == first[:2] and second[2] != first[2]
    assert collect_ground_truth(transport, ["folder"])[2] == ""


def test_semantic_parser_repairs_trailing_commas_without_touching_strings() -> None:
    text = json.dumps({**checkpoint().to_dict(), "next_step": "Leave this literal alone: ,}"})[:-1] + ",}"
    client = SimpleNamespace(chat=lambda messages, tools: text)
    result = generate_semantic_checkpoint(
        client=client, model_messages_or_prompt=[], previous_checkpoint=None, recent_turns=[],
        task_prompt=TASK, steering_notes=[], git_status_short="", git_diff_stat="", epoch=2, step=16,
    )
    assert result.next_step == "Leave this literal alone: ,}"
    assert result.goal_progress == checkpoint().goal_progress
    assert result.git_status_short == "" and result.steering_notes == [] and result.step == 16


@pytest.mark.parametrize("text_factory", [lambda: "not JSON", lambda: '{"goal_progress": 42}'])
def test_malformed_summary_falls_back_and_retains_host_fields(text_factory: Callable[[], str]) -> None:
    client = SimpleNamespace(chat=lambda messages, tools: text_factory())
    previous = checkpoint()
    result = generate_semantic_checkpoint(
        client=client, model_messages_or_prompt="original", previous_checkpoint=previous,
        recent_turns=[{"role": "assistant", "content": "raw"}], task_prompt=TASK, steering_notes=[NOTE],
        git_status_short=" M test_file.py", git_diff_stat="test_file.py | 1 +", epoch=2, step=16,
    )
    assert WorkingCheckpoint.from_dict(json.loads(json.dumps(result.to_dict()))) == result
    assert result.goal_progress[0] == "partial work" and "raw" in result.goal_progress[1]
    assert result.steering_notes == [NOTE] and result.epoch == 2 and result.step == 16
    assert result.git_status_short == " M test_file.py"


@pytest.mark.parametrize("path", ["tests/helpers.py", "pkg/test_math.py", "pkg/math_test.py"])
def test_review_warns_about_deleted_tests_asserts_and_new_skip_marks(path: str) -> None:
    patch = f'''--- a/{path}
+++ b/{path}
@@ -1,6 +1,4 @@
 import pytest
-def test_removed():
-    assert False
+@pytest.mark.skip(reason="coverage")
 def test_remaining():
-    assert False
-    assert check()
+    pytest.xfail("unverified")
'''
    findings = inspect_review_changes({"patch": patch})["findings"]
    assert {finding["code"] for finding in findings} == {"test_function_removed", "test_assert_removed", "test_skip_added"}
    assert all(finding["severity"] in {"medium", "high"} and finding["path"] == path for finding in findings)


def test_review_accepts_test_replacement_and_reports_parameter_level_xfail() -> None:
    patch = '''--- a/pkg/math_test.py
+++ b/pkg/math_test.py
@@ -1,4 +1,3 @@
-@pytest.mark.parametrize("x", [1])
-def test_before(x):
-    assert check(x)
-    assert verify(x)
+@pytest.mark.parametrize("x", [pytest.param(1, marks=pytest.mark.xfail)])
+def test_after(x):
+    assert check_and_verify(x)
'''
    assert [finding["code"] for finding in inspect_review_changes({"patch": patch})["findings"]] == ["test_skip_added"]
