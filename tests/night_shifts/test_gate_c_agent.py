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
from night_shifts.gate_c_agent import GateCError, make_gate_c_session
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


def test_large_batch_does_not_partially_execute(tmp_path: Path) -> None:
    client = ChatClient([LLMResponse(None, [
        NativeToolCall(f"c{i}", "write_file", {"source": "code", "path": f"{i}.txt", "content": "x"})
        for i in range(9)
    ])])
    with _guest(tmp_path) as (transport, hello):
        output = make_gate_c_session(client=client, task_prompt="inspect")(transport, hello)
    assert output and output["status"] == "tool_limit_reached" and output["tool_calls"] == 0
    assert list((tmp_path / "guest").glob("*.txt")) == []
