"""Sandbox rail projection tests using only the offline SQLite queue."""

import json
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from editing.model import SandboxApplyPlan, SandboxJobPlan
from editing.store import EditStore
from night_shifts.sandbox_queue import (
    ApprovedSandboxJob,
    SandboxLimits,
    SandboxQueue,
    SandboxQueueError,
)
from runtime.remote import RemoteRuntimeClient
from runtime.sandbox_rail import (
    dismiss_sandbox_jobs,
    list_sandbox_workers,
    resume_sandbox_job,
    steer_sandbox_job,
)
from runtime.server import create_server
from runtime.wire import public_frame
from tests.runtime_helpers import make_runtime

PROPOSED_ID = "sbx-" + "a" * 32


def enqueue(queue, name, *, max_cost_usd=0.0, job_id=None):
    root = queue.path.parent
    return queue.enqueue(ApprovedSandboxJob(
        profile_json='{"private": "profile-secret"}', preview_sha256="b" * 64,
        provider="fixture", model="fixture-model", task_prompt="private task prompt",
        work_root=root / "work", review_dir=root / name, limits=SandboxLimits(max_steps=36, max_cost_usd=max_cost_usd),
    ), job_id=job_id).job_id


def start_worker(queue):
    job_id = queue.claim_next_job("fixture", max_concurrent=2).job_id
    sandbox_id = job_id.removeprefix("sbx-")
    queue.mark_running(job_id, "fixture", sandbox_id=sandbox_id, vm_id=str(UUID(hex=sandbox_id)))
    return job_id


def propose_job(store, db_path):
    return store.propose_sandbox_job(db_path.parent, SandboxJobPlan(
        job_id=PROPOSED_ID, profile_json="{}", preview_summary_json="{}", preview_sha256="b" * 64,
        provider="fixture", model="fixture-model", task_prompt="private proposed prompt",
        queue_db_path=str(db_path), runs_root=str(db_path.parent / "runs"), max_steps=36,
    ), "private proposal diff")[0]


def propose_apply(store, db_path, job_id):
    return store.propose_sandbox_apply(db_path.parent, SandboxApplyPlan(
        job_id=job_id, preview_sha256="b" * 64, bundle_sha256="c" * 64,
        queue_db_path=str(db_path), review_dir=str(db_path.parent / "review"), sources=[], files=[],
    ), "private apply diff")[0]


def finish(queue, job_id, *, status="completed", cleanup="cleaned"):
    queue.complete_job(job_id, "fixture", status=status, cleanup_status=cleanup,
                       session_status="completed" if status == "completed" else None)


def test_projection_and_sorting(tmp_path):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    store = EditStore()
    proposal = propose_job(store, queue.path)
    completed = enqueue(queue, "completed")
    assert queue.claim_next_job("fixture").job_id == completed
    finish(queue, completed)
    running = enqueue(queue, "running")
    assert queue.claim_next_job("fixture").job_id == running
    queued = enqueue(queue, "queued")
    assert list_sandbox_workers(store, db_path=queue.path)[0]["state"] == "running"  # provisioning
    queue.mark_running(running, "fixture", sandbox_id="b" * 32, vm_id="cccccccc-cccc-cccc-cccc-cccccccccccc")
    queue.renew_lease(running, "fixture", steps=18, tool_calls=7)

    workers = list_sandbox_workers(store, db_path=queue.path)
    assert [(w["job_id"], w["state"]) for w in workers] == [
        (running, "running"), (queued, "queued"), (PROPOSED_ID, "proposed"), (completed, "completed"),
    ]
    assert workers[0] == {
        "key": running, "job_id": running, "state": "running", "provider": "fixture", "model": "fixture-model",
        "steps": 18, "max_steps": 36, "tool_calls": 7, "pending_id": None, "error_code": None,
        "cleanup_status": "pending", "session_status": None, "epoch": 0, "estimated_cost_usd": 0.0,
        "max_cost_usd": 0.0, "resume_count": 0, "tooltip": f"{running} · running (18/36) · fixture-model",
    }
    assert workers[2]["key"] == f"pending:{proposal.id}"
    assert workers[2]["pending_id"] == proposal.id
    assert "private" not in json.dumps(workers)


def test_active_worker_order_does_not_follow_heartbeats(tmp_path, monkeypatch):
    clock = count(1000)
    monkeypatch.setattr("night_shifts.sandbox_queue.time", SimpleNamespace(time=lambda: next(clock)))
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    first = enqueue(queue, "first")
    second = enqueue(queue, "second")
    assert (start_worker(queue), start_worker(queue)) == (first, second)

    for steps, job_id in enumerate((first, second, first, second), 1):
        queue.renew_lease(job_id, "fixture", steps=steps)
        workers = list_sandbox_workers(None, db_path=queue.path)
        assert [(w["job_id"], w["state"]) for w in workers] == [(second, "running"), (first, "running")]
        assert next(w for w in workers if w["job_id"] == job_id)["steps"] == steps


def test_active_worker_creation_time_ties_use_job_id(tmp_path, monkeypatch):
    monkeypatch.setattr("night_shifts.sandbox_queue.time", SimpleNamespace(time=lambda: 1000))
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    first = enqueue(queue, "first", job_id="sbx-" + "1" * 32)
    second = enqueue(queue, "second", job_id="sbx-" + "2" * 32)
    assert (start_worker(queue), start_worker(queue)) == (first, second)
    # The queue itself returns equal timestamps in reverse row order.
    assert [job.job_id for job in queue.list_jobs()] == [second, first]
    assert [w["job_id"] for w in list_sandbox_workers(None, db_path=queue.path)] == [first, second]


@pytest.mark.parametrize(("session_status", "reason"), [
    ("paused_quota", "quota"), ("paused_stall", "stalled"),
    ("paused_budget", "budget"), ("paused_disk_low", "disk low"),
])
def test_paused_visibility_and_legacy_telemetry(tmp_path, session_status, reason):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    job_id = enqueue(queue, "paused", max_cost_usd=12.34567)
    queue.claim_next_job("fixture")
    queue.renew_lease(job_id, "fixture", compactions=3)
    queue.pause_job(job_id, "fixture", cleanup_status="cleaned", session_status=session_status)
    enqueue(queue, "newer")
    paused, queued = list_sandbox_workers(None, db_path=queue.path, limit=1)
    assert paused["job_id"] == job_id and paused["state"] == "paused" and queued["state"] == "queued"
    assert paused["session_status"] == session_status
    assert paused["epoch"] == 3 and paused["resume_count"] == 0
    assert paused["estimated_cost_usd"] == 0.0 and paused["max_cost_usd"] == 12.3457
    assert f"paused ({reason})" in paused["tooltip"]
    assert "epoch 3" in paused["tooltip"] and "$0.00/$12.35" in paused["tooltip"]
    assert dismiss_sandbox_jobs([job_id], db_path=queue.path) == []


def test_allowlisted_telemetry_with_optional_queue_fields(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    job_id = enqueue(queue, "telemetry")
    row = vars(queue.get(job_id)) | {"epoch": 8, "estimated_cost_usd": 2.34567, "resume_count": 2, "compactions": 4}
    monkeypatch.setattr(SandboxQueue, "list_jobs", lambda self, **kwargs: [SimpleNamespace(**row)])
    worker, = list_sandbox_workers(None, db_path=queue.path)
    assert worker["epoch"] == 8 and worker["resume_count"] == 2 and worker["estimated_cost_usd"] == 2.3457
    assert "epoch 8" in worker["tooltip"] and "\u00b7 $2.35" in worker["tooltip"] and "$2.35/" not in worker["tooltip"]

    row.update(session_status="safety_halted", status="failed")
    assert list_sandbox_workers(None, db_path=queue.path)[0]["session_status"] == "safety_halted"
    row.update(status="paused", session_status="private-credential", epoch=-3, resume_count=-1)
    for cost in ("private-credential", float("inf"), float("nan"), -1, None):
        row["estimated_cost_usd"] = cost
        worker, = list_sandbox_workers(None, db_path=queue.path)
        assert worker["session_status"] is None
        assert worker["epoch"] == worker["resume_count"] == 0
        assert worker["estimated_cost_usd"] == 0.0
        assert "\u00b7 paused (0/36)" in worker["tooltip"]
        assert "private" not in json.dumps(worker, allow_nan=False)


def test_safe_controls_and_queue_transitions(tmp_path):
    path = tmp_path / "queue.sqlite3"
    with pytest.raises(ValueError, match="job ID"):
        steer_sandbox_job("../bad-id", "note", db_path=path)
    with pytest.raises(ValueError, match="job ID"):
        resume_sandbox_job("../bad-id", db_path=path)
    with pytest.raises(SandboxQueueError, match="does not exist"):
        resume_sandbox_job(PROPOSED_ID, db_path=path)
    assert not path.exists()

    queue = SandboxQueue(path)
    job_id = enqueue(queue, "controlled", max_cost_usd=5.0)
    with pytest.raises(SandboxQueueError, match="unknown sandbox job"):
        steer_sandbox_job(PROPOSED_ID, "note", db_path=path)
    for message in ("", " \t", "x" * 4001):
        with pytest.raises(ValueError, match="message"):
            steer_sandbox_job(job_id, message, db_path=path)
    assert queue.drain_steering_notes(job_id) == []
    with pytest.raises(SandboxQueueError, match="only a paused job"):
        resume_sandbox_job(job_id, db_path=path)
    messages = ["x" * 4000, "Keep   This Case", "private paused note"]
    for state, message in zip(("queued", "running", "paused"), messages, strict=True):
        assert queue.get(job_id).status == state
        ack = steer_sandbox_job(job_id, message, db_path=path)
        assert set(ack) == {"job_id", "note_id", "created_at"} and ack["job_id"] == job_id
        if state == "queued":
            queue.claim_next_job("fixture")
            queue.mark_running(job_id, "fixture", sandbox_id="a" * 32, vm_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
        elif state == "running":
            queue.pause_job(job_id, "fixture", cleanup_status="cleaned", session_status="paused_budget")

    with pytest.raises(ValueError, match="max_steps"):
        resume_sandbox_job(job_id, extra_steps=2400, db_path=path)
    assert queue.get(job_id).status == "paused"
    assert resume_sandbox_job(job_id, extra_steps=6, extra_deadline_seconds=3600.0, max_cost_usd=7.5, db_path=path) == {
        "job_id": job_id, "status": "queued", "resume_count": 1, "max_steps": 42,
        "max_tool_calls": 200, "deadline_seconds": 4500.0, "max_cost_usd": 7.5,
    }
    assert queue.drain_steering_notes(job_id) == messages
    worker, = list_sandbox_workers(None, db_path=path)
    assert worker["state"] == "queued" and worker["session_status"] is None and worker["resume_count"] == 1
    queue.request_cancel(job_id)
    with pytest.raises(SandboxQueueError, match="terminal"):
        steer_sandbox_job(job_id, "late", db_path=path)


@pytest.mark.parametrize("decision", ["applied", "rejected"])
def test_pending_apply_and_reviewed_auto_hide(tmp_path, decision):
    store = EditStore()
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    job_id = enqueue(queue, "review")
    queue.claim_next_job("fixture")
    finish(queue, job_id)
    edit = propose_apply(store, queue.path, job_id)
    worker, = list_sandbox_workers(store, db_path=queue.path)
    assert worker["state"] == "apply_pending"
    assert worker["pending_id"] == edit.id
    assert f"ready in F9 (apply #{edit.id})" in worker["tooltip"]
    assert dismiss_sandbox_jobs([job_id], edit_store=store, db_path=queue.path) == []
    if decision == "applied":
        store.begin_sandbox_apply(edit.id)
        store.finish_sandbox_apply(edit.id, "applied")
    else:
        store.reject(edit.id)
    assert list_sandbox_workers(store, db_path=queue.path) == []


@pytest.mark.parametrize("cleanup", ["unknown", "cleanup_failed"])
def test_hold_survives_review_dismissal_and_scan_limit(tmp_path, cleanup):
    store = EditStore()
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    hold = enqueue(queue, "hold")
    queue.claim_next_job("fixture")
    finish(queue, hold, status="failed", cleanup=cleanup)
    edit = propose_apply(store, queue.path, hold)
    store.reject(edit.id)
    sidecar = queue.path.with_suffix(".sqlite3.reviewed.json")
    sidecar.write_text(json.dumps([hold]), encoding="utf-8")
    queued = enqueue(queue, "queued")
    assert [(w["job_id"], w["state"]) for w in list_sandbox_workers(store, db_path=queue.path, limit=1)] == [
        (queued, "queued"), (hold, "cleanup_hold"),
    ]
    assert dismiss_sandbox_jobs([hold, queued], edit_store=store, db_path=queue.path) == []
    queue.record_verified_cleanup(hold)
    assert [w["job_id"] for w in list_sandbox_workers(store, db_path=queue.path)] == [queued]


def test_dismissal_persistence_bound_and_atomic_replace(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    sidecar = queue.path.with_suffix(".sqlite3.reviewed.json")
    first, second = (enqueue(queue, name) for name in ("first", "second"))
    queue.request_cancel(first)
    queue.request_cancel(second)
    old_ids = [f"sbx-{n:032x}" for n in range((65536 - 1) // 39)]
    sidecar.write_text(json.dumps(old_ids, separators=(",", ":")), encoding="utf-8")
    assert [w["state"] for w in list_sandbox_workers(None, db_path=queue.path)] == ["cancelled", "cancelled"]
    assert dismiss_sandbox_jobs([first, first, "unrecognized"], db_path=queue.path) == [first]
    before = sidecar.read_bytes()
    assert len(before) <= 65536 and json.loads(before)[-1] == first
    assert [w["job_id"] for w in list_sandbox_workers(None, db_path=queue.path)] == [second]

    replace = Path.replace

    def fail_replace(temp, target):
        assert temp.parent == target.parent and temp != target
        assert json.loads(temp.read_bytes())[-1] == second
        assert target.read_bytes() == before
        raise OSError("simulated failed rename")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert dismiss_sandbox_jobs(db_path=queue.path) == []
    assert sidecar.read_bytes() == before
    assert list(tmp_path.glob("*.reviewed.json*")) == [sidecar]
    monkeypatch.setattr(Path, "replace", replace)
    assert dismiss_sandbox_jobs(db_path=queue.path) == [second]
    assert list_sandbox_workers(None, db_path=queue.path) == []


def test_missing_corrupt_queue_and_corrupt_sidecar(tmp_path):
    path = tmp_path / "queue.sqlite3"
    assert list_sandbox_workers(None, db_path=path) == []
    assert dismiss_sandbox_jobs(db_path=path) == []
    assert not path.exists()
    path.write_bytes(b"not a database")
    assert list_sandbox_workers(None, db_path=path) == []
    store = EditStore()
    propose_job(store, path)
    assert [w["state"] for w in list_sandbox_workers(store, db_path=path)] == ["proposed"]
    path.unlink()
    queue = SandboxQueue(path)
    job_id = enqueue(queue, "finished")
    queue.request_cancel(job_id)
    sidecar = path.with_suffix(".sqlite3.reviewed.json")
    for payload in (b"{bad json", json.dumps([job_id]).encode() + b" " * 65536):
        sidecar.write_bytes(payload)
        assert [w["job_id"] for w in list_sandbox_workers(None, db_path=path)] == [job_id]


def test_wire_rail_updates_without_conversation_events(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(queue.path))
    runtime, _ = make_runtime(tmp_path)
    client = RemoteRuntimeClient("http://127.0.0.1:8765", "x" * 32)
    try:
        assert client.sandbox_workers() == []
        job_id = enqueue(queue, "job")
        before = public_frame(runtime, "server")
        client._ingest(before)
        assert client.sandbox_workers() == before["sandbox_workers"]
        client.sandbox_workers()[0]["state"] = "tampered"
        assert client.sandbox_workers()[0]["state"] == "queued"
        queue.request_cancel(job_id)
        after = public_frame(runtime, "server", before["snapshot"]["sequence"])
        assert after["events"] == []
        assert after["state"] != before["state"]  # Existing WebSocket change detector sees the update.
        client._ingest(after)
        assert client.sandbox_workers()[0]["state"] == "cancelled"
        assert "private task prompt" not in json.dumps(after)
        del after["sandbox_workers"]
        client._ingest(after)
        assert client.sandbox_workers() == []  # Older servers omit the field.
    finally:
        runtime.close()


def test_websocket_pushes_queue_only_updates_and_dismissal(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(queue.path))
    runtime, _ = make_runtime(tmp_path)
    token = "x" * 32
    app = create_server(runtime, token=token)
    with (
        TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {token}"}) as client,
        client.websocket_connect("ws://127.0.0.1/v1/events") as stream,
    ):
        initial = stream.receive_json()
        assert initial["sandbox_workers"] == []
        job_id = enqueue(queue, "job")
        queued = stream.receive_json()
        assert queued["sandbox_workers"][0]["state"] == "queued"
        assert queued["snapshot"]["sequence"] == initial["snapshot"]["sequence"]
        queue.request_cancel(job_id)
        assert stream.receive_json()["sandbox_workers"][0]["state"] == "cancelled"
        response = client.post("/v1/commands", json={
            "request_id": "1" * 32,
            "server_id": app.state.server_id,
            "operation": "dismiss_sandbox_workers",
            "arguments": {"job_ids": [job_id]},
        })
        assert response.status_code == 200
        assert response.json()["result"] == [job_id]
        assert stream.receive_json()["sandbox_workers"] == []
