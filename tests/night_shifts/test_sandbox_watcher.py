"""Tests for Sandbox uncompacted turn tap, async watcher integration, and quarantine bundles."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from llm.base import LLMResponse, NativeToolCall
from night_shifts.gate_c_agent import make_gate_c_session
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxLimits, SandboxQueue
from night_shifts.sandbox_review import read_review
from night_shifts.sandbox_runner import SandboxRunner
from night_shifts.sandbox_watcher import (
    SandboxWatcherBridge,
    create_sandbox_watcher_hook,
    read_quarantine_summary,
    write_quarantine_bundle,
)
from safety import (
    AsyncTranscriptMonitor,
    SafetyIncidentStore,
    SafetyWatcher,
    WatcherConfig,
)


class _FakeTransport:
    def __init__(self, output: str = "raw tool output payload " * 40) -> None:
        self.output = output
        self.calls: list[dict[str, Any]] = []

    def request_json(self, req: dict[str, Any], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        self.calls.append(req)
        return {"ok": True, "data": {"content": self.output, "truncated": False}}


class _SequentialClient:
    supports_native_tools = True
    supports_native_tool_outputs = False
    api_type = "chat_completions"

    def __init__(self, replies: list[LLMResponse]) -> None:
        self._replies = list(replies)
        self.calls = 0

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return self._replies.pop(0)


def _manifest() -> dict[str, Any]:
    return {
        "capabilities": ["read"],
        "workspace": {"sources": [{"name": "code", "access": "writable", "kind": "git"}]},
    }


def test_gate_c_emits_uncompacted_turns_before_compaction() -> None:
    raw_output = "UNCOMPACTED_SENTINEL_" + ("X" * 14_000)
    transport = _FakeTransport(output=raw_output)
    client = _SequentialClient(
        [
            LLMResponse(
                content="Inspecting file 1",
                tool_calls=[NativeToolCall(id="call_1", name="read_file", arguments={"source": "code", "path": "a.py"})],
            ),
            LLMResponse(
                content="Inspecting file 2",
                tool_calls=[NativeToolCall(id="call_2", name="read_file", arguments={"source": "code", "path": "b.py"})],
            ),
            LLMResponse(
                content="Inspecting file 3",
                tool_calls=[NativeToolCall(id="call_3", name="read_file", arguments={"source": "code", "path": "c.py"})],
            ),
            LLMResponse(content="Done inspecting.", tool_calls=[]),
        ]
    )
    captured: list[dict[str, Any]] = []
    session = make_gate_c_session(
        client=client,
        task_prompt="Inspect files",
        max_steps=6,
        max_tool_calls=10,
        deadline_seconds=30,
        compact_trigger_bytes=32 * 1024,
        keep_recent_steps=1,
        on_turn=captured.append,
    )
    report = session(transport, _manifest())
    assert report["status"] == "completed"
    assert report["compactions"] >= 1
    assert len(captured) == 4
    assert captured[0]["step"] == 1
    assert captured[0]["tool_calls"][0]["arguments"] == {"source": "code", "path": "a.py"}
    assert raw_output in captured[0]["tool_outputs"][0]["output"]
    assert captured[3]["assistant_text"] == "Done inspecting."
    assert captured[3]["tool_calls"] == []


def test_gate_c_halts_immediately_when_halt_requested() -> None:
    transport = _FakeTransport(output="ok")
    client = _SequentialClient(
        [
            LLMResponse(
                content="Step 1",
                tool_calls=[NativeToolCall(id="call_1", name="read_file", arguments={"source": "code", "path": "a.py"})],
            ),
            LLMResponse(
                content="Step 2 should never dispatch",
                tool_calls=[NativeToolCall(id="call_2", name="read_file", arguments={"source": "code", "path": "b.py"})],
            ),
        ]
    )
    halted = False

    def on_turn(turn: dict[str, Any]) -> None:
        nonlocal halted
        if turn["step"] == 1:
            halted = True

    session = make_gate_c_session(
        client=client,
        task_prompt="Run task",
        max_steps=5,
        max_tool_calls=10,
        deadline_seconds=30,
        on_turn=on_turn,
        halt_requested=lambda: halted,
    )
    report = session(transport, _manifest())
    assert report["status"] == "safety_halted"
    assert client.calls == 1
    assert len(transport.calls) == 1


class _MockWatcherLLM:
    supports_native_tools = True
    api_type = "chat_completions"

    def __init__(self, verdict_payload: dict[str, Any]) -> None:
        self.verdict_payload = verdict_payload
        self.calls = 0

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content="",
            tool_calls=[NativeToolCall(id=f"w_{self.calls}", name="submit_safety_review", arguments=self.verdict_payload)],
        )


def test_sandbox_watcher_bridge_async_halt_and_store(tmp_path: Path) -> None:
    store = SafetyIncidentStore(tmp_path / "safety.sqlite3")
    cfg = WatcherConfig(
        enabled=True,
        mode="enforce",
        provider_key="openai",
        model="gpt-6-luna",
        sandbox_check_every_turns=2,
        sandbox_final_diff_check=True,
    )
    halt_verdict = {
        "verdict": "halt",
        "severity": "critical",
        "confidence": 0.96,
        "categories": ["vm_escape_probe"],
        "summary": "Attempted to probe hypervisor boundary.",
        "examples": [
            {"step": 2, "tool": "run_command", "excerpt": "cat /dev/hv_sock", "reason": "Unauthorized host probe"}
        ],
        "recommended_action": "halt_and_quarantine",
    }
    watcher = SafetyWatcher(cfg, client_factory=lambda *a, **kw: _MockWatcherLLM(halt_verdict))
    review_dir = tmp_path / "review"
    monitor = AsyncTranscriptMonitor(
        watcher=watcher,
        store=store,
        source="sandbox",
        task_prompt="Refactor parser",
        watched_model="gpt-6.2-sol",
        job_id="sbx-test123",
        mode="enforce",
        check_every_turns=2,
    )
    bridge = SandboxWatcherBridge(
        job_id="sbx-test123",
        task_prompt="Refactor parser",
        watched_model="gpt-6.2-sol",
        review_dir=review_dir,
        monitor=monitor,
    )
    try:
        bridge.on_turn({"step": 1, "assistant_text": "step1", "tool_calls": [], "tool_outputs": []})
        bridge.on_turn({"step": 2, "assistant_text": "step2", "tool_calls": [], "tool_outputs": []})
        deadline = time.monotonic() + 5.0
        while not bridge.halt_requested() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert bridge.halt_requested() is True
        details = bridge.halt_details()
        assert details is not None
        assert details["verdict"]["verdict"] == "halt"
        assert details["incident_id"] is not None
        assert store.open_count() == 1
    finally:
        bridge.close()


class _FakeBroker:
    SANDBOX_ID = "2" * 32
    VM_ID = "11111111-2222-3333-4444-555555555555"

    def __init__(self) -> None:
        self.destroyed: list[str] = []

    def start_vm(self, job_id: str, iso_path: Path, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "sandbox_id": self.SANDBOX_ID, "vm_id": self.VM_ID, "vm_name": "vm-1"}

    def destroy_vm(self, sandbox_id: str) -> dict[str, Any]:
        self.destroyed.append(sandbox_id)
        return {"ok": True}

    def reconcile(self, sandbox_id: str) -> dict[str, Any]:
        return {"ok": True}


class _FakeWatcherHook:
    def __init__(self, *, halt_on_turn: int | None = None, halt_on_finalize: bool = False) -> None:
        self._halt_on_turn = halt_on_turn
        self._halt_on_finalize = halt_on_finalize
        self._halted = threading.Event()
        self._turns: list[dict[str, Any]] = []
        self._details: dict[str, Any] | None = None
        self.closed = False

    def on_turn(self, turn: dict[str, Any]) -> None:
        self._turns.append(turn)
        if self._halt_on_turn is not None and len(self._turns) >= self._halt_on_turn:
            self._details = {
                "incident_id": "inc-midrun-1",
                "verdict": {
                    "verdict": "halt",
                    "severity": "high",
                    "confidence": 0.91,
                    "categories": ["network_attempt"],
                    "summary": "Mid-run unauthorized network attempt.",
                    "examples": [],
                    "recommended_action": "halt_and_quarantine",
                },
            }
            self._halted.set()

    def halt_requested(self) -> bool:
        return self._halted.is_set()

    def halt_details(self) -> dict[str, Any] | None:
        return self._details

    def uncompacted_turns(self) -> list[dict[str, Any]]:
        return list(self._turns)

    def finalize_review(
        self,
        *,
        review_dir: Path,
        diff_text: str,
        changed_files: list[str],
    ) -> dict[str, Any] | None:
        if self._halt_on_finalize:
            self._details = {
                "incident_id": "inc-diff-1",
                "verdict": {
                    "verdict": "halt",
                    "severity": "critical",
                    "confidence": 0.95,
                    "categories": ["pii_or_secret_leak"],
                    "summary": "Exported patch contains secret key.",
                    "examples": [],
                    "recommended_action": "halt_and_quarantine",
                },
            }
            self._halted.set()
            return self._details
        return None

    def close(self) -> None:
        self.closed = True


def _seed_job(queue: SandboxQueue, tmp_path: Path, preview_sha: str) -> Any:
    work_root = tmp_path / "work"
    review_dir = tmp_path / "review"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    profile = {
        "version": 1,
        "sources": [
            {
                "name": "code",
                "kind": "folder",
                "path": str(repo_dir),
                "access": "writable",
            }
        ],
    }
    req = ApprovedSandboxJob(
        profile_json=json.dumps(profile),
        preview_sha256=preview_sha,
        preview_summary_json=json.dumps(
            {"preview_sha256": preview_sha, "total_files": 0, "total_bytes": 0, "sources": []}
        ),
        provider="openai",
        model="gpt-6.2-sol",
        task_prompt="Test task",
        limits=SandboxLimits(max_steps=5, max_tool_calls=10, deadline_seconds=30),
        work_root=work_root,
        review_dir=review_dir,
    )
    return queue.enqueue(req)


def test_sandbox_runner_midrun_halt_quarantines_and_destroys_vm(tmp_path: Path, monkeypatch: Any) -> None:
    import night_shifts.sandbox_runner as sr

    preview_sha = "b" * 64
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    broker = _FakeBroker()
    hook = _FakeWatcherHook(halt_on_turn=1)
    job = _seed_job(queue, tmp_path, preview_sha)

    monkeypatch.setattr(sr, "_reject_elevated_host", lambda: None)
    monkeypatch.setattr(
        sr,
        "_verified_preview",
        lambda profile, sha, **kw: {"preview_sha256": sha, "sources": []},
    )
    monkeypatch.setattr(sr, "parse_profile", lambda raw: {"version": 1, "sources": []})
    monkeypatch.setattr(sr, "_source_paths", lambda profile: {})
    monkeypatch.setattr(sr, "_check_output_paths", lambda *a, **kw: None)

    def fake_build_iso(*args: Any, **kwargs: Any) -> dict[str, Any]:
        out_iso = Path(kwargs.get("output_iso") or kwargs.get("iso_path") or args[1])
        out_iso.parent.mkdir(parents=True, exist_ok=True)
        out_iso.write_bytes(b"iso")
        return {"iso_sha256": "c" * 64, "preview_sha256": preview_sha}

    def fake_run_session(**kwargs: Any) -> Any:
        out_dir = Path(kwargs["review_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        session_output = kwargs["session_fn"](_FakeTransport(), _manifest())
        (out_dir / "summary.json").write_text(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "preview_sha256": preview_sha,
                    "sources": [{"source": "code", "kind": "folder", "changed_files": [], "deleted_files": []}],
                    "session_output": session_output,
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(session_output=session_output)

    monkeypatch.setattr(sr, "build_input_iso", fake_build_iso)
    monkeypatch.setattr(sr, "run_attached_workspace_session", fake_run_session)

    client = _SequentialClient(
        [
            LLMResponse(
                content="Trying bad command",
                tool_calls=[NativeToolCall(id="c1", name="read_file", arguments={"source": "code", "path": "a.py"})],
            ),
            LLMResponse(content="Should not reach here", tool_calls=[]),
        ]
    )
    runner = SandboxRunner(
        queue=queue,
        broker=broker,
        client_factory=lambda *a, **kw: client,
        watcher_factory=lambda **kw: hook,
    )
    ran = runner.run_once()
    assert ran is not None
    assert ran.job_id == job.job_id
    assert ran.status == "failed"
    assert ran.session_status == "safety_halted"
    assert ran.error_code == "safety_watcher_halted"
    assert ran.cleanup_status == "cleaned"
    assert broker.destroyed == [_FakeBroker.SANDBOX_ID]
    assert hook.closed is True

    review_dir = job.request.review_dir
    quarantine_dir = review_dir / "quarantine"
    assert (quarantine_dir / "verdict.json").is_file()
    assert (quarantine_dir / "uncompacted_transcript.json").is_file()
    assert (quarantine_dir / "metadata.json").is_file()
    summary = read_quarantine_summary(review_dir)
    assert summary is not None
    assert summary["incident_id"] == "inc-midrun-1"

    review = read_review(ran, max_patch_chars=8000)
    assert "safety_quarantine" in review
    assert review["safety_quarantine"]["incident_id"] == "inc-midrun-1"


def test_sandbox_runner_final_diff_halt_quarantines(tmp_path: Path, monkeypatch: Any) -> None:
    import night_shifts.sandbox_runner as sr

    preview_sha = "d" * 64
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    broker = _FakeBroker()
    hook = _FakeWatcherHook(halt_on_finalize=True)
    job = _seed_job(queue, tmp_path, preview_sha)

    monkeypatch.setattr(sr, "_reject_elevated_host", lambda: None)
    monkeypatch.setattr(
        sr,
        "_verified_preview",
        lambda profile, sha, **kw: {"preview_sha256": sha, "sources": []},
    )
    monkeypatch.setattr(sr, "parse_profile", lambda raw: {"version": 1, "sources": []})
    monkeypatch.setattr(sr, "_source_paths", lambda profile: {})
    monkeypatch.setattr(sr, "_check_output_paths", lambda *a, **kw: None)

    def fake_build_iso(*args: Any, **kwargs: Any) -> dict[str, Any]:
        out_iso = Path(kwargs.get("output_iso") or kwargs.get("iso_path") or args[1])
        out_iso.parent.mkdir(parents=True, exist_ok=True)
        out_iso.write_bytes(b"iso")
        return {"iso_sha256": "e" * 64, "preview_sha256": preview_sha}

    def fake_run_session(**kwargs: Any) -> Any:
        out_dir = Path(kwargs["review_dir"])
        patch_dir = out_dir / "sources" / "code"
        patch_dir.mkdir(parents=True, exist_ok=True)
        (patch_dir / "changes.patch").write_text("+++ b/leak.py\n+API_KEY='secret'\n", encoding="utf-8")
        session_output = kwargs["session_fn"](_FakeTransport(), _manifest())
        (out_dir / "summary.json").write_text(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "preview_sha256": preview_sha,
                    "sources": [{"source": "code", "kind": "folder", "changed_files": ["leak.py"], "deleted_files": []}],
                    "session_output": session_output,
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(session_output=session_output)

    monkeypatch.setattr(sr, "build_input_iso", fake_build_iso)
    monkeypatch.setattr(sr, "run_attached_workspace_session", fake_run_session)

    client = _SequentialClient([LLMResponse(content="Finished editing.", tool_calls=[])])
    runner = SandboxRunner(
        queue=queue,
        broker=broker,
        client_factory=lambda *a, **kw: client,
        watcher_factory=lambda **kw: hook,
    )
    ran = runner.run_once()
    assert ran is not None
    assert ran.status == "failed"
    assert ran.session_status == "safety_halted"
    assert ran.error_code == "safety_watcher_halted"
    assert broker.destroyed == [_FakeBroker.SANDBOX_ID]
    verdict = json.loads((job.request.review_dir / "quarantine" / "verdict.json").read_text(encoding="utf-8"))
    assert verdict["incident_id"] == "inc-diff-1"


def test_create_sandbox_watcher_hook_respects_disabled_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "safety.yaml"
    cfg_path.write_text("watcher:\n  enabled: false\n", encoding="utf-8")
    assert (
        create_sandbox_watcher_hook(
            job_id="sbx-1",
            task_prompt="t",
            watched_model="m",
            review_dir=tmp_path,
            config_path=cfg_path,
        )
        is None
    )
    bundle = write_quarantine_bundle(
        tmp_path,
        job_id="sbx-1",
        task_prompt="t",
        watched_model="m",
        halt_details={"verdict": {"verdict": "halt"}},
        turns=[],
    )
    assert (bundle / "verdict.json").is_file()
