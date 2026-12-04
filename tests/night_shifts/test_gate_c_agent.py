"""Gate C model loops against the real guest RPC handler, without Hyper-V or an API."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm.base import LLMResponse, NativeToolCall, NativeToolOutput
from night_shifts import gate_c_agent
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_c_agent import GateCError, GateCProgress, make_gate_c_session
from night_shifts.guest.worker_daemon import GuestWorkerHandler, serve_connection

Reply = str | LLMResponse


class ChatClient:
    supports_native_tools = True
    supports_native_tool_outputs = False
    api_type = "chat_completions"

    def __init__(self, replies: list[Reply]) -> None:
        self.replies = iter(replies)
        self.messages: list[list[dict]] = []
        self.tools: list[dict] = []

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             tool_choice: str | dict | None = None) -> Reply:
        assert tool_choice == "auto"
        self.messages.append(list(messages))
        self.tools = tools or []
        return next(self.replies)

    def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> Reply:
        raise AssertionError("chat completions must use message history")


class StructuredClient(ChatClient):
    supports_native_tool_outputs = True
    api_type = "anthropic_messages"

    def __init__(self, replies: list[Reply]) -> None:
        super().__init__(replies)
        self.outputs: list[list[NativeToolOutput]] = []

    def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> Reply:
        self.outputs.append(tool_outputs)
        return next(self.replies)


def _call(name: str, ident: str, **args: Any) -> LLMResponse:
    return LLMResponse(None, [NativeToolCall(ident, name, args)])


@contextmanager
def _guest(tmp_path: Path) -> Iterator[tuple[FramedSocketTransport, dict[str, Any]]]:
    source = tmp_path / "guest"
    source.mkdir()
    (source / "calc.py").write_bytes(b"return a - b\n")
    handler = GuestWorkerHandler({"sources": [
        {"name": "code", "kind": "git", "access": "writable", "backing_path": str(source)},
        {"name": "reference", "kind": "folder", "access": "read-only", "backing_path": str(source)},
    ]})
    host, guest = socket.socketpair()
    with host, guest:
        thread = threading.Thread(target=serve_connection, args=(guest, handler), daemon=True)
        thread.start()
        transport = FramedSocketTransport(host)
        try:
            yield transport, transport.request_json({"op": "hello"})["data"]
        finally:
            transport.close()
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_chat_tools_with_signature_and_actual_guest_shell(tmp_path: Path) -> None:
    extra = {"google": {"thought_signature": "opaque"}}
    client = ChatClient([
        LLMResponse(None, [NativeToolCall("c1", "list_files", {"source": "code"}, extra)]),
        _call("read_file", "c2", source="code", path="calc.py", start_line=1),
        _call("apply_patch", "c3", source="code", path="calc.py", find="a - b", replace="a + b"),
        _call("run_command", "c4", source="code", command="echo GATE_C_OK"),
        "Checked the fix.",
    ])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="repair calc")(transport, hello)
    assert output and output["status"] == "completed" and output["steps"] == 5
    assert output["tool_calls"] == 4 and all(row["ok"] for row in output["transcript"])
    assert (tmp_path / "guest" / "calc.py").read_bytes() == b"return a + b\n"
    assert client.messages[1][2]["tool_calls"][0]["extra_content"] == extra
    assert client.messages[1][3]["tool_call_id"] == "c1"
    assert "GATE_C_OK" in client.messages[-1][-1]["content"]
    assert str(tmp_path) not in client.messages[0][0]["content"]
    assert "GATE_C_OK" not in json.dumps(output)
    assert {tool["function"]["name"] for tool in client.tools} == {
        "list_files", "read_file", "search_text", "apply_patch", "write_file", "run_command",
    }


@pytest.mark.parametrize("api_type", ["anthropic_messages", "responses"])
def test_structured_errors_and_read_only_recovery(tmp_path: Path, api_type: str) -> None:
    client = StructuredClient([
        LLMResponse(None, [
            NativeToolCall("ro", "write_file", {"source": "reference", "path": "x", "content": "no"}),
            NativeToolCall("invalid", "read_file", {"source": "code", "path": "calc.py", "start_line": True}),
            NativeToolCall("unknown", "shutdown", {}),
            NativeToolCall("escape", "read_file", {"source": "code", "path": "../secret"}),
        ]),
        _call("write_file", "fix", source="code", path="calc.py", content="corrected\n"),
        LLMResponse("Done."),
    ])
    client.api_type = api_type
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="repair calc")(transport, hello)
    assert output and output["status"] == "completed"
    assert len(client.messages) == 1
    assert [item.call_id for item in client.outputs[0]] == ["ro", "invalid", "unknown", "escape"]
    assert all(item.is_error for item in client.outputs[0])
    assert "read_only_source" in client.outputs[0][0].output
    assert "invalid_path" in client.outputs[0][3].output
    assert not client.outputs[1][0].is_error
    assert not (tmp_path / "guest" / "x").exists()
    assert (tmp_path / "guest" / "calc.py").read_bytes() == b"corrected\n"
    assert client.tools[0]["name"] == "list_files"


def test_step_limit_truncation_and_one_shot(tmp_path: Path) -> None:
    client = StructuredClient([
        _call("read_file", "large", source="code", path="large.txt"),
        _call("list_files", "list", source="code"),
    ])
    with _guest(tmp_path) as (transport, hello):
        (tmp_path / "guest" / "large.txt").write_bytes(b"data" * 10_000)
        session = make_gate_c_session(client=client, task_prompt="inspect", max_steps=2)
        output = session(transport, hello)
        with pytest.raises(GateCError, match="cannot be reused"):
            session(transport, hello)
    assert output and (output["status"], output["steps"], output["tool_calls"]) == ("max_steps_reached", 2, 2)
    observation = client.outputs[0][0].output
    assert len(observation.encode("utf-8")) <= 32 * 1024 and "output truncated" in observation


def test_expired_after_model_does_not_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marks = iter((0.0, 0.0, 5.0))
    monkeypatch.setattr(gate_c_agent, "time", SimpleNamespace(monotonic=marks.__next__))
    client = ChatClient([_call("write_file", "late", source="code", path="late.txt", content="bad")])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="inspect", deadline_seconds=1)(transport, hello)
    assert output and (output["status"], output["steps"], output["tool_calls"]) == ("timed_out", 1, 0)
    assert not (tmp_path / "guest" / "late.txt").exists()


def test_cancelled_before_provider_call(tmp_path: Path) -> None:
    client = ChatClient([])
    progress: list[GateCProgress] = []
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(
            client=client, task_prompt="inspect", cancellation_requested=lambda: True, on_progress=progress.append,
        )(transport, hello)
    assert (output["status"], output["steps"], output["tool_calls"]) == ("cancelled", 0, 0)
    assert client.messages == []
    assert progress == [{"steps": 0, "tool_calls": 0, "compactions": 0, "last_tool": None}]


def test_cancelled_after_provider_reply_does_not_dispatch(tmp_path: Path) -> None:
    client = ChatClient([_call("write_file", "late", source="code", path="late.txt", content="no")])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(
            client=client, task_prompt="inspect", cancellation_requested=lambda: bool(client.messages),
        )(transport, hello)
    assert (output["status"], output["steps"], output["tool_calls"]) == ("cancelled", 1, 0)
    assert not (tmp_path / "guest" / "late.txt").exists()


def test_cancel_between_tool_calls_reports_partial_progress(tmp_path: Path) -> None:
    client = ChatClient([LLMResponse(None, [
        NativeToolCall("first", "write_file", {"source": "code", "path": "first.txt", "content": "yes"}),
        NativeToolCall("second", "write_file", {"source": "code", "path": "second.txt", "content": "no"}),
    ])])
    progress: list[GateCProgress] = []
    written = tmp_path / "guest" / "first.txt"
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(
            client=client, task_prompt="inspect", cancellation_requested=written.exists, on_progress=progress.append,
        )(transport, hello)
    assert (output["status"], output["steps"], output["tool_calls"]) == ("cancelled", 1, 1)
    assert written.read_text(encoding="utf-8") == "yes"
    assert not (tmp_path / "guest" / "second.txt").exists()
    assert progress == [{"steps": 1, "tool_calls": 1, "compactions": 0, "last_tool": "write_file"}]


def test_progress_callback_failure_is_nonfatal(tmp_path: Path) -> None:
    client = ChatClient([_call("list_files", "first", source="code"), "Done."])
    progress: list[GateCProgress] = []

    def report(item: GateCProgress) -> None:
        progress.append(item)
        raise OSError("telemetry unavailable")

    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="inspect", on_progress=report)(transport, hello)
    assert output["status"] == "completed"
    assert [(item["steps"], item["tool_calls"]) for item in progress] == [(1, 1), (2, 1)]


def test_large_batch_does_not_partially_execute(tmp_path: Path) -> None:
    client = ChatClient([LLMResponse(None, [
        NativeToolCall(f"c{i}", "write_file", {"source": "code", "path": f"{i}.txt", "content": "x"})
        for i in range(17)
    ])])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="inspect")(transport, hello)
    assert output and output["status"] == "tool_limit_reached" and output["tool_calls"] == 0
    assert list((tmp_path / "guest").glob("*.txt")) == []


def test_sixteen_tool_batch_and_budget_are_all_or_nothing(tmp_path: Path) -> None:
    calls = [NativeToolCall(f"c{i}", "list_files", {"source": "code"}) for i in range(16)]
    client = ChatClient([LLMResponse(None, calls), LLMResponse(None, [
        NativeToolCall("new", "write_file", {"source": "code", "path": "late.txt", "content": "no"}),
        NativeToolCall("last", "list_files", {"source": "code"}),
    ])])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="inspect", max_tool_calls=17)(transport, hello)
    assert (output["status"], output["tool_calls"]) == ("tool_limit_reached", 16)
    assert not (tmp_path / "guest" / "late.txt").exists()


def test_chat_masks_old_observations_and_large_write_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra = {"google": {"thought_signature": "opaque"}}
    written = "WRITE_BODY" * 850
    old_observation = "OLD_FILE_DATA" * 1700
    recent_observation = "RECENT_FILE_DATA" * 1400
    grep_command = "echo RAW_COMMAND"
    command_output = "COMMAND_DATA" * 1850

    def command(_self: GuestWorkerHandler, args: dict) -> dict:
        assert args["command"] == grep_command
        return {"exit_code": 0, "timed_out": False, "stdout": command_output}

    monkeypatch.setattr(GuestWorkerHandler, "_op_run_command", command)
    client = ChatClient([
        LLMResponse(None, [NativeToolCall("write", "write_file", {
            "source": "code", "path": "written.txt", "content": written,
        }, extra)]),
        _call("read_file", "old", source="reference", path="old.txt"),
        _call("run_command", "cmd", source="code", command=grep_command),
        _call("read_file", "recent", source="reference", path="recent.txt"),
        _call("list_files", "last", source="code"),
        "Done.",
    ])
    with _guest(tmp_path) as (transport, hello):
        (tmp_path / "guest" / "old.txt").write_text(old_observation, encoding="utf-8")
        (tmp_path / "guest" / "recent.txt").write_text(recent_observation, encoding="utf-8")
        output = make_gate_c_session(
            client=client, task_prompt="Inspect.", max_history_bytes=64 * 1024,
            compact_trigger_bytes=32 * 1024, keep_recent_steps=2,
        )(transport, hello)
    assert output["status"] == "completed" and output["compactions"] >= 1
    assert (tmp_path / "guest" / "written.txt").read_text(encoding="utf-8") == written
    final = client.messages[-1]
    assert final[:2] == client.messages[0]
    call = final[2]["tool_calls"][0]
    assert call["id"] == "write" and call["extra_content"] == extra
    assert json.loads(call["function"]["arguments"]) == {
        "source": "code", "path": "written.txt", "content": "[Gate C compacted earlier argument]",
    }
    assert written in client.messages[1][2]["tool_calls"][0]["function"]["arguments"]
    observations = {msg["tool_call_id"]: msg for msg in final if msg["role"] == "tool"}
    assert 'read_file source="reference" path="old.txt" ok=true original_bytes=' in observations["old"]["content"]
    assert 'run_command source="code" cwd="." ok=true original_bytes=' in observations["cmd"]["content"]
    assert grep_command not in observations["cmd"]["content"]
    assert "OLD_FILE_DATA" not in json.dumps(final) and "COMMAND_DATA" not in json.dumps(final)
    recent = next(msg for msg in client.messages[-2] if msg.get("tool_call_id") == "recent")
    assert recent_observation in recent["content"] and observations["recent"] == recent
    assert "compacted earlier tool result" not in observations["last"]["content"]
    assert all(marker not in json.dumps(output) for marker in ("RAW_COMMAND", "WRITE_BODY", "OLD_FILE_DATA"))


class ResettableClient(StructuredClient):
    def __init__(self, replies: list[Reply]) -> None:
        super().__init__(replies)
        self.events: list[str] = []
        self.awaiting_outputs = False

    def reset_conversation(self) -> None:
        assert self.awaiting_outputs
        self.events.append("reset")
        self.awaiting_outputs = False

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             tool_choice: str | dict | None = None) -> Reply:
        assert not self.awaiting_outputs
        self.events.append("chat")
        reply = super().chat(messages, tools, tool_choice)
        self.awaiting_outputs = isinstance(reply, LLMResponse) and bool(reply.tool_calls)
        return reply

    def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> Reply:
        assert self.awaiting_outputs
        self.events.append("submit")
        reply = super().submit_tool_outputs(tool_outputs)
        self.awaiting_outputs = isinstance(reply, LLMResponse) and bool(reply.tool_calls)
        return reply


@pytest.mark.parametrize("api_type", ["anthropic_messages", "responses"])
def test_structured_compaction_resets_and_replays_completed_turns(tmp_path: Path, api_type: str) -> None:
    client = ResettableClient([
        *(_call("read_file", f"read{i}", source="code", path=f"f{i}.txt") for i in range(3)),
        _call("list_files", "list", source="code"),
        "Done.",
    ])
    client.api_type = api_type
    with _guest(tmp_path) as (transport, hello):
        for i in range(3):
            (tmp_path / "guest" / f"f{i}.txt").write_text(f"file_{i}_body" * 1150, encoding="utf-8")
        output = make_gate_c_session(
            client=client, task_prompt="Inspect.", max_history_bytes=64 * 1024,
            compact_trigger_bytes=32 * 1024, keep_recent_steps=2,
        )(transport, hello)
    assert output["status"] == "completed" and output["compactions"] == 1
    assert client.events == ["chat", "submit", "submit", "reset", "chat", "submit"]
    assert [[result.call_id for result in batch] for batch in client.outputs] == [["read0"], ["read1"], ["list"]]
    replay = client.messages[1]
    assert replay[:2] == client.messages[0]
    for index, msg in enumerate(replay[2::2]):
        assert msg["role"] == "assistant" and "tool_calls" not in msg
        assert f'read_file source="code" path="f{index}.txt"' in msg["content"]
    assert "file_0_body" not in json.dumps(replay)
    assert "compacted earlier tool result" in replay[3]["content"]
    assert replay[5]["content"] == client.outputs[1][0].output
    assert "file_2_body" * 1150 in replay[7]["content"]


@pytest.mark.parametrize(("client_type", "trigger"), [(StructuredClient, 32 * 1024), (ChatClient, 0)])
def test_context_limit_without_usable_compaction(
    tmp_path: Path, client_type: type[ChatClient], trigger: int,
) -> None:
    client = client_type([_call("read_file", f"large{i}", source="code", path="large.txt") for i in range(3)])
    with _guest(tmp_path) as (transport, hello):
        (tmp_path / "guest" / "large.txt").write_bytes(b"data" * 10_000)
        output = make_gate_c_session(
            client=client, task_prompt="inspect", max_history_bytes=64 * 1024,
            compact_trigger_bytes=trigger, keep_recent_steps=1,
        )(transport, hello)
    assert output["status"] == "context_limit_reached" and output["compactions"] == 0


def test_increased_limit_upper_bounds_are_accepted() -> None:
    assert callable(make_gate_c_session(client=ChatClient([]), task_prompt="inspect", max_steps=200,
                                        max_tool_calls=500, deadline_seconds=7200, keep_recent_steps=20,
                                        max_history_bytes=8 * 1024 * 1024))


@pytest.mark.parametrize(("name", "value"), [
    ("max_steps", 201), ("max_steps", True), ("max_tool_calls", 501), ("max_tool_calls", 1.5),
    ("deadline_seconds", 7201), ("deadline_seconds", True), ("deadline_seconds", float("nan")),
    ("deadline_seconds", float("inf")), ("keep_recent_steps", 0), ("keep_recent_steps", 21),
    ("compact_trigger_bytes", True), ("compact_trigger_bytes", 32767), ("compact_trigger_bytes", 2 * 1024 * 1024),
    ("max_history_bytes", 65535), ("max_history_bytes", 8 * 1024 * 1024 + 1),
])
def test_invalid_session_limits_are_rejected(name: str, value: Any) -> None:
    with pytest.raises(ValueError, match=name):
        make_gate_c_session(client=ChatClient([]), task_prompt="inspect", **{name: value})
