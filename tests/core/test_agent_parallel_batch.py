"""Exercise the parallel read path and its ordered, single-threaded bookkeeping."""

from queue import Queue
from threading import Event, get_ident

import pytest

from config import MAX_BATCH_TOOL_CALLS
from core.agent import Agent
from core.protocol import ToolCall
from core.tool_progress import PRIVILEGED_EVIDENCE_PREFIX, evidence_progress
from core.tool_registry import ToolRegistry, ToolSpec
from llm.base import LLMResponse, NativeToolCall
from night_shifts.models import ToolCallStatus
from night_shifts.storage import ToolCallStore
from runtime.chat_store import ChatStore
from runtime.state import AgentState, ApiType, ModelConfig


class NoopClient:
    supports_native_tool_outputs = False

    def __init__(self, *, replay: bool = False, replies: tuple[str | LLMResponse, ...] = ()):
        self.supports_native_tools = replay or any(isinstance(reply, LLMResponse) for reply in replies)
        self.uses_local_replay = replay
        self.api_type: ApiType = "responses" if replay else "chat_completions"
        self.replies = iter(replies)

    def chat(self, messages, tools=None, tool_choice=None):
        return next(self.replies, "done")

    def submit_tool_outputs(self, tool_outputs):
        pytest.fail("not a native tool client")


def _agent(tmp_path, tools, *, llm=None, audit=None, **callbacks):
    llm = llm if llm is not None else NoopClient()
    state = AgentState(
        cwd=tmp_path,
        model_config=ModelConfig("fixture", "Fixture", "fixture-model", None, None, llm.api_type),
        chat_store=ChatStore(tmp_path / "history"),
        tool_call_store=audit,
    )
    registry = ToolRegistry()
    for name, function in tools.items():
        registry.register(ToolSpec(name, function, "test tool", {}))
    return Agent("test prompt", state, llm, tool_registry=registry, **callbacks)


def test_parallel_reads_finish_out_of_order_but_report_in_order_on_agent_thread(tmp_path):
    agent_thread = get_ident()
    fast_finished = Event()
    finished: Queue[tuple[str, int]] = Queue()
    events = []
    execution_ids = {}
    audit_ids = {}

    def slow_read(path):
        evidence_progress(f"reading {path}")
        # A serial execution cannot reach the second call to set this event.
        assert fast_finished.wait(timeout=5), "second read did not run concurrently"
        finished.put(("read_file", get_ident()))
        raise RuntimeError("file vanished")

    def fast_read(path):
        evidence_progress(f"stat {path}")
        finished.put(("file_info", get_ident()))
        fast_finished.set()
        return f"info: {path}"

    def log(kind, detail):
        assert get_ident() == agent_thread
        events.append((kind, detail))

    class AuditedStore(ToolCallStore):
        def start(self, record):
            log("audit_started", record.tool_name)
            identity = super().start(record)
            audit_ids[identity] = record.tool_name
            return identity

        def complete(self, call_id, *, status, result=None, error=None, completed_at=None):
            log("audit_finished", audit_ids[call_id])
            super().complete(call_id, status=status, result=result, error=error, completed_at=completed_at)
            if status == ToolCallStatus.FAILED:
                raise RuntimeError("fixture audit callback error")

    def on_execution(kind, record):
        log(kind, record["tool"])
        if kind == "tool_started":
            assert record["status"] == "running"
            execution_ids[record["tool"]] = record["id"]
        else:
            assert record["id"] == execution_ids[record["tool"]]

    audit = AuditedStore(tmp_path / "audit.sqlite3")
    agent = _agent(tmp_path, {"read_file": slow_read, "file_info": fast_read}, audit=audit,
                   on_execution=on_execution, on_debug=lambda msg: log("debug", msg),
                   on_error=lambda msg: log("error", msg), on_tool=lambda msg: log("progress", msg))
    events.clear()  # Ignore initialization diagnostics.
    calls = [ToolCall("read_file", {"path": "slow"}), ToolCall("file_info", {"path": "fast"})]

    records = agent._execute_tool_batch(calls)

    completed = [finished.get_nowait(), finished.get_nowait()]
    assert [name for name, _ in completed] == ["file_info", "read_file"]
    assert len({agent_thread, *(thread for _, thread in completed)}) == 3
    assert [(r.index, r.total, r.action, r.tool_input, r.status) for r in records] == [
        (1, 2, "read_file", {"path": "slow"}, "failed"),
        (2, 2, "file_info", {"path": "fast"}, "success"),
    ]
    assert "file vanished" in (records[0].error or "")
    assert records[1].observation == "info: fast"
    assert "fail-fast=false" in agent._format_batch_tool_report(records)
    assert len(set(execution_ids.values())) == 2
    assert {r.tool_name: r.status for r in audit.list_recent()} == {
        "read_file": ToolCallStatus.FAILED, "file_info": ToolCallStatus.SUCCESS,
    }
    assert events == [
        ("tool_started", "read_file"), ("audit_started", "read_file"),
        ("tool_started", "file_info"), ("audit_started", "file_info"),
        ("progress", PRIVILEGED_EVIDENCE_PREFIX + "reading slow"), ("error", records[0].error),
        ("audit_finished", "read_file"), ("debug", "TOOL AUDIT COMPLETION FAILED: fixture audit callback error"),
        ("tool_finished", "read_file"), ("progress", PRIVILEGED_EVIDENCE_PREFIX + "stat fast"),
        ("audit_finished", "file_info"), ("tool_finished", "file_info"),
    ]


@pytest.mark.parametrize("action", [
    "cd", "propose_file_edit", "run_shell_command", "run_elevated_shell_command", "knowledge_search", "http_get",
])
@pytest.mark.parametrize("fail", [False, True])
def test_mixed_batch_stays_sequential_and_fail_fast(tmp_path, action, fail):
    invoked = []

    def read(label):
        invoked.append((label, get_ident()))
        if fail and label == "before":
            raise RuntimeError("read failed")
        return label

    def non_read():
        invoked.append((action, get_ident()))
        return "non-read-only call"

    agent = _agent(tmp_path, {"read_file": read, action: non_read})
    records = agent._execute_tool_batch([
        ToolCall("read_file", {"label": "before"}), ToolCall(action, {}), ToolCall("read_file", {"label": "after"}),
    ])

    expected = ["before"] if fail else ["before", action, "after"]
    assert invoked == [(label, get_ident()) for label in expected]
    assert [r.status for r in records] == (["failed", "skipped", "skipped"] if fail else ["success"] * 3)
    assert "fail-fast=true" in agent._format_batch_tool_report(records)


def test_replayed_reads_keep_sequential_durable_execution_ids(tmp_path):
    events = []

    def read(path):
        events.append(("invoke", path, get_ident()))
        return path

    def on_execution(kind, record):
        assert get_ident() == agent_thread
        events.append((kind, record["arguments"]["path"], record["id"]))

    agent_thread = get_ident()
    agent = _agent(tmp_path, {"read_file": read}, llm=NoopClient(replay=True), on_execution=on_execution)
    records = agent._execute_tool_batch([ToolCall("read_file", {"path": p}) for p in ("first", "second")])

    a, b = [r.execution_id for r in records]
    assert a and b and a != b
    assert events == [
        ("tool_started", "first", a), ("invoke", "first", agent_thread), ("tool_finished", "first", a),
        ("tool_started", "second", b), ("invoke", "second", agent_thread), ("tool_finished", "second", b),
    ]


def test_mixed_batch_is_sequential_even_if_mutation_exceeds_limit(tmp_path):
    invoked = []
    reply = LLMResponse(content=None, tool_calls=[
        *(NativeToolCall(f"read-{i}", "pwd", {}) for i in range(MAX_BATCH_TOOL_CALLS)),
        NativeToolCall("overflow", "cd", {}),
    ])

    def pwd():
        invoked.append(get_ident())
        return str(tmp_path)

    agent = _agent(tmp_path, {"pwd": pwd}, llm=NoopClient(replies=(reply,)))
    assert agent.step("read paths") == "done"
    assert invoked == [get_ident()] * MAX_BATCH_TOOL_CALLS
    outputs = [m for m in agent.messages if m["role"] == "tool"]
    assert len(outputs) == MAX_BATCH_TOOL_CALLS + 1
    assert outputs[-1]["tool_call_id"] == "overflow"
    assert "limit exceeded" in outputs[-1]["content"]
