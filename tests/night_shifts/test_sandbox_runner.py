"""Offline supervisor lifecycle, cancellation, real guest RPC and review export."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from llm.base import LLMResponse, NativeToolCall, NativeToolOutput
from night_shifts import sandbox_runner
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import parse_profile
from night_shifts.gate_c_live import _fixture
from night_shifts.guest.worker_daemon import GuestWorkerHandler, serve_connection
from night_shifts.sandbox_broker_client import BrokerOutcomeUnknown, BrokerRejected
from night_shifts.sandbox_policy import SandboxPolicy
from night_shifts.sandbox_queue import (
    ApprovedSandboxJob,
    SandboxQueue,
    SandboxQueueError,
)
from night_shifts.sandbox_runner import SandboxRunner

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_SBX = "2" * 32
_VM = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _sufficient_disk_space(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise lifecycle code independently of the test host's disk capacity.
    monkeypatch.setattr(sandbox_runner, "check_free_disk_bytes", lambda _: (True, 20 * 1024**3))


class FakeBroker:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.start_unknown = False
        self.busy = False
        self.destroy_unknown = False
        self.host: socket.socket | None = None
        self.guest: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.ready: dict[str, Any] | None = None

    def start_vm(self, job_id: str, iso_path: Path, *, memory_mb: int, cpus: int, iso_sha256: str) -> dict[str, str]:
        assert (memory_mb, cpus) == (4096, 2) and hashlib.sha256(iso_path.read_bytes()).hexdigest() == iso_sha256
        self.events.append(("start", job_id))
        if self.busy:
            raise BrokerRejected("broker_busy")
        if self.start_unknown:
            raise BrokerOutcomeUnknown("4" * 32)
        if self.ready is not None:
            import pycdlib

            disc = pycdlib.PyCdlib()
            disc.open(str(iso_path))
            try:
                with disc.open_file_from_iso(rr_path="/sealed.json") as stream:
                    sealed = json.load(stream)
                with disc.open_file_from_iso(rr_path="/manifest.json") as stream:
                    manifest = json.load(stream)
                files = [entry for source in manifest["sources"] for entry in source["entries"]
                         if entry["kind"] == "file"]
                self.ready.update(manifest_sha256=sealed["manifest_sha256"], preview_sha256=sealed["preview_sha256"],
                                  total_files=len(files), total_bytes=sum(entry["size"] for entry in files))
            finally:
                disc.close()
            self.host, self.guest = socket.socketpair()
            handler = GuestWorkerHandler(self.ready)
            self.thread = threading.Thread(target=serve_connection, args=(self.guest, handler), daemon=True)
            self.thread.start()
        return {"sandbox_id": _SBX, "vm_id": _VM}

    def connect(self, vm_id: str) -> FramedSocketTransport:
        assert self.host is not None and vm_id == _VM
        return FramedSocketTransport(self.host)

    def destroy_vm(self, sandbox_id: str) -> dict[str, bool]:
        self.events.append(("destroy", sandbox_id))
        if self.host is not None:
            self.host.close()
        if self.guest is not None:
            self.guest.close()
        if self.thread is not None:
            self.thread.join(timeout=3)
            assert not self.thread.is_alive()
        if self.destroy_unknown:
            raise BrokerOutcomeUnknown("5" * 32)
        return {"ok": True}

    def reconcile(self, job_id: str) -> dict[str, bool]:
        self.events.append(("reconcile", job_id))
        return {"ok": True}


class ChatClient:
    supports_native_tools = True
    supports_native_tool_outputs = False
    api_type = "chat_completions"

    def __init__(self, queue: SandboxQueue, job_id: str, *, cancel: bool = False):
        self.queue, self.job_id, self.cancel = queue, job_id, cancel
        self.turns = 0

    def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> LLMResponse | str:
        raise AssertionError('Chat-completions fixture must not use a native continuation')

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             tool_choice: str | dict | None = None) -> LLMResponse | str:
        self.turns += 1
        if self.turns == 1:
            if self.cancel:
                self.queue.request_cancel(self.job_id)
            return LLMResponse(None, [NativeToolCall("fix", "apply_patch", {
                "source": "code", "path": "calc.py", "find": "a - b", "replace": "a + b",
            })])
        assert messages[-1]["tool_call_id"] == "fix"
        return "The patch was written."


def _enqueue(root: Path, queue: SandboxQueue, *, review: str = "review", policy: SandboxPolicy | None = None) -> tuple[str, Path, dict[str, Any]]:
    repo = root / "fixture"
    if not repo.exists():
        _fixture(repo)
    profile = canonical({"version": 1, "sources": [{
        "name": "code", "kind": "git", "path": str(repo), "access": "writable", "allow_unpublished": True,
    }]})
    preview = build_preview(parse_profile(profile))
    job = queue.enqueue(ApprovedSandboxJob(
        profile.decode("ascii"), str(preview["preview_sha256"]), "openai", "gpt-6.2-sol", "Fix add.",
        root / "workspace", root / review, policy=policy or SandboxPolicy(),
    ))
    return job.job_id, repo, preview


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("destroy_unknown", [False, True])
def test_runner_full_review_and_cancellation(tmp_path: Path, cancel: bool, destroy_unknown: bool) -> None:
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    job_id, host_repo, _ = _enqueue(tmp_path, queue)
    guest_repo = _fixture(tmp_path / "guest")
    broker = FakeBroker()
    broker.destroy_unknown = destroy_unknown
    broker.ready = {"read_only_verified": True, "sources": [{
        "name": "code", "kind": "git", "access": "writable", "backing_path": str(guest_repo),
    }]}
    client = ChatClient(queue, job_id, cancel=cancel)
    runner = SandboxRunner(queue, broker=broker, client_factory=lambda _, __: client, transport_factory=broker.connect)
    result = runner.run_once()
    assert result is not None
    expected_status = "cancelled" if cancel else ("failed" if destroy_unknown else "completed")
    assert result.status == expected_status and result.cleanup_status == ("unknown" if destroy_unknown else "cleaned")
    assert (result.steps, result.tool_calls) == ((1, 0) if cancel else (2, 1))
    assert result.vm_id == _VM and result.sandbox_id == _SBX
    bundle = tmp_path / "review"
    with (bundle / "summary.json").open(encoding="utf-8") as stream:
        summary = json.load(stream)
    assert summary["job_id"] == job_id
    assert summary["session_output"]["status"] == ("cancelled" if cancel else "completed")
    patch = (bundle / "sources/code/changes.patch").read_text(encoding="utf-8")
    assert ("+    return a + b" in patch) is not cancel
    assert "return a - b" in (host_repo / "calc.py").read_text(encoding="utf-8")
    assert broker.events == [("start", job_id), ("destroy", _SBX)]


def test_uncertain_start_holds_slot_and_reconciles_only_on_request(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    first, _repo, _ = _enqueue(tmp_path, queue)
    second, _repo, _ = _enqueue(tmp_path, queue, review="second-review")
    broker = FakeBroker()
    broker.start_unknown = True
    runner = SandboxRunner(queue, broker=broker, client_factory=lambda *_: ChatClient(queue, first))
    result = runner.run_once()
    assert result is not None and result.job_id == first and result.cleanup_status == "unknown"
    assert runner.run_once() is None
    assert broker.events == [("start", first)]
    runner.serve_forever(exit_on_cleanup_hold=True)
    assert broker.events == [("start", first)]  # Detached serve releases the lock but never reconciles.
    assert runner.reconcile(first).cleanup_status == "cleaned"
    assert broker.events[-1] == ("reconcile", first)
    result = runner.run_once()
    assert result is not None and result.job_id == second


@pytest.mark.parametrize('concurrency', [1, 2])
def test_busy_broker_requeues_only_when_parallel(tmp_path: Path, concurrency: int) -> None:
    queue = SandboxQueue(tmp_path / 'queue.db')
    job_id, _, _ = _enqueue(tmp_path, queue)
    broker = FakeBroker()
    broker.busy = True
    runner = SandboxRunner(queue, broker=broker, client_factory=lambda *_: ChatClient(queue, job_id),
                           max_concurrent=concurrency)
    result = runner.run_once()
    assert result is not None and result.job_id == job_id
    assert broker.events == [('start', job_id)]
    if concurrency == 1:
        assert (result.status, result.cleanup_status, result.error_code) == ('failed', 'cleaned', 'broker_busy')
    else:
        assert (result.status, result.cleanup_status, result.error_code) == ('queued', 'pending', None)
        assert runner.run_once() is None  # Back off before retrying the legacy broker.


def test_parallel_runner_dispatches_disjoint_jobs_and_keeps_supervisor_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = SandboxQueue(tmp_path / 'queue.db')
    first, _, _ = _enqueue(tmp_path, queue, policy=SandboxPolicy(('core/**',)))
    second, _, _ = _enqueue(tmp_path, queue, review='review-2', policy=SandboxPolicy(('tests/**',)))
    started = threading.Barrier(3, timeout=10)
    stop, release = threading.Event(), threading.Event()

    class BlockingBroker(FakeBroker):
        def start_vm(self, job_id: str, iso_path: Path, *, memory_mb: int, cpus: int, iso_sha256: str) -> dict[str, str]:
            result = super().start_vm(job_id, iso_path, memory_mb=memory_mb, cpus=cpus, iso_sha256=iso_sha256)
            started.wait()
            assert release.wait(10)
            return result

    def session(**kwargs: Any) -> SimpleNamespace:
        del kwargs
        return SimpleNamespace(session_output={'status': 'completed'})

    monkeypatch.setattr(sandbox_runner, 'run_attached_workspace_session', session)
    runner = SandboxRunner(queue, broker=BlockingBroker(), client_factory=lambda *_: ChatClient(queue, first),
                           poll_interval=0.02, max_concurrent=2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        supervisor = pool.submit(runner.serve_forever, stop)
        try:
            started.wait()
            assert {job.job_id for job in queue.list_jobs(status='provisioning')} == {first, second}
            stop.set()
            with pytest.raises(SandboxQueueError, match='active supervisor'):
                runner.run_once()
        finally:
            stop.set()
            release.set()
        supervisor.result(timeout=10)
    assert {job.job_id for job in queue.list_jobs(status='completed')} == {first, second}


def test_runner_uses_approved_policy_in_gate_c_and_exports_stop_telemetry(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / 'queue.db')
    policy = SandboxPolicy(('tests/**',), max_repeated_failures=1)
    job_id, _, _ = _enqueue(tmp_path, queue, policy=policy)
    guest_repo = _fixture(tmp_path / 'guest')
    broker = FakeBroker()
    broker.ready = {'read_only_verified': True, 'sources': [
        {'name': 'code', 'kind': 'git', 'access': 'writable', 'backing_path': str(guest_repo)},
    ]}
    runner = SandboxRunner(queue, broker=broker, client_factory=lambda *_: ChatClient(queue, job_id),
                           transport_factory=broker.connect)
    result = runner.run_once()
    assert result is not None and (result.status, result.session_status, result.cleanup_status) == (
        'failed', 'policy_stopped', 'cleaned',
    )
    summary = json.loads((result.request.review_dir / 'summary.json').read_bytes())
    assert summary['session_output']['policy_violations'] == 1
    assert summary['session_output']['stop_reason'] == 'max_repeated_failures'
    assert (result.request.review_dir / 'sources/code/changes.patch').read_bytes() == b''
