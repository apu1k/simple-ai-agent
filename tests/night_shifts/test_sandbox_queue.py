"""Offline queue tests; no controller, provider, or Hyper-V dependency."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from night_shifts import sandbox_queue
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxLimits, SandboxQueue, SandboxQueueError


def _request(root: Path, name: str, *, depends_on: str | None = None) -> ApprovedSandboxJob:
    return ApprovedSandboxJob(
        profile_json='{"version": 1, "sources": []}', preview_sha256="1" * 64,
        provider="openai", model="gpt-6.2-sol", task_prompt="Check the fixture.",
        work_root=root / "work", review_dir=root / "review" / name, depends_on_job_id=depends_on,
    )


def test_reopen_and_atomic_fifo_claim(tmp_path: Path) -> None:
    db = tmp_path / "queue.db"
    queue = SandboxQueue(db)
    first = queue.enqueue(_request(tmp_path, "first"))
    second = queue.enqueue(_request(tmp_path, "second"))
    others = [SandboxQueue(db), SandboxQueue(db)]
    gate = Barrier(2, timeout=5)

    def claim(i: int):
        gate.wait()
        return others[i].claim_next_job(f"runner-{i}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [job for job in pool.map(claim, range(2)) if job is not None]
    assert len(claims) == 1
    active = claims[0]
    assert active.job_id == first.job_id and active.status == "provisioning"
    assert active.runner_id is not None
    queue.mark_running(active.job_id, active.runner_id, sandbox_id="a" * 32,
                       vm_id="12345678-1234-4321-1234-123456789abc")
    queue.complete_job(active.job_id, active.runner_id, status="completed", cleanup_status="cleaned",
                       session_status="completed")
    next_job = queue.claim_next_job("other")
    assert next_job is not None and next_job.job_id == second.job_id
    assert queue.list_jobs(status="completed")[0].job_id == first.job_id


def test_dependencies_order_execution_and_propagate_failure(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / "queue.db")
    first = queue.enqueue(_request(tmp_path, "first"))
    second = queue.enqueue(_request(tmp_path, "second", depends_on=first.job_id))
    third = queue.enqueue(_request(tmp_path, "third", depends_on=second.job_id))
    with pytest.raises(SandboxQueueError, match="unknown"):
        queue.enqueue(_request(tmp_path, "missing", depends_on="not-enqueued"))
    assert queue.claim_next_job("runner") == queue.get(first.job_id)
    assert queue.claim_next_job("runner") is None
    queue.complete_job(first.job_id, "runner", status="failed", cleanup_status="cleaned", error_code="test_failed")
    for job in (second, third):
        stored = queue.get(job.job_id)
        assert stored is not None and stored.status == "cancelled"
        assert stored.cleanup_status == "cleaned" and stored.error_code == "dependency_not_completed"
    assert queue.claim_next_job("runner") is None
    with pytest.raises(SandboxQueueError, match="dependency"):
        queue.enqueue(_request(tmp_path, "new", depends_on=first.job_id))


def test_dependency_cannot_run_until_model_and_cleanup_complete(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / "queue.db")
    first = queue.enqueue(_request(tmp_path, "first"))
    second = queue.enqueue(_request(tmp_path, "second", depends_on=first.job_id))
    queue.claim_next_job("runner")
    assert queue.get(second.job_id) == second
    with pytest.raises(ValueError, match="verified cleanup"):
        queue.complete_job(first.job_id, "runner", status="completed", cleanup_status="unknown",
                           session_status="completed")
    queue.mark_running(first.job_id, "runner", sandbox_id="b" * 32, vm_id="12345678-1234-4321-1234-123456789abc")
    queue.complete_job(first.job_id, "runner", status="completed", cleanup_status="cleaned", session_status="completed")
    active = queue.claim_next_job("second-runner")
    assert active is not None and active.job_id == second.job_id


def test_cancellation_and_progress_are_durable(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / "queue.db")
    skip = queue.enqueue(_request(tmp_path, "skip"))
    cancel = queue.request_cancel(skip.job_id)
    assert cancel.status == "cancelled" and cancel.cleanup_status == "cleaned"
    eligible = queue.enqueue(_request(tmp_path, "active"))
    job = queue.claim_next_job("runner")
    assert job is not None and job.job_id == eligible.job_id
    queue.mark_running(job.job_id, "runner", sandbox_id="c" * 32, vm_id="12345678-1234-4321-1234-123456789abc")
    assert not queue.is_cancellation_requested(job.job_id, "runner")
    queue.renew_lease(job.job_id, "runner", steps=4, tool_calls=7, compactions=2)
    queue.renew_lease(job.job_id, "runner", steps=3)
    assert queue.request_cancel(job.job_id).status == "running"
    assert queue.is_cancellation_requested(job.job_id, "runner")
    with pytest.raises(SandboxQueueError, match="lease"):
        queue.renew_lease(job.job_id, "different-runner")
    cancelled = queue.complete_job(job.job_id, "runner", status="cancelled", cleanup_status="cleaned",
                                   session_status="cancelled")
    assert (cancelled.steps, cancelled.tool_calls, cancelled.compactions) == (4, 7, 2)
    assert cancelled.last_heartbeat_at is not None and cancelled.lease_expires_at is None


def test_expired_lease_fails_closed_until_verified_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [100.0]
    monkeypatch.setattr(sandbox_queue, "time", SimpleNamespace(time=lambda: clock[0]))
    queue = SandboxQueue(tmp_path / "queue.db")
    first = queue.enqueue(_request(tmp_path, "first"))
    second = queue.enqueue(_request(tmp_path, "second"))
    queue.claim_next_job("stale", lease_seconds=3)
    assert queue.recover_interrupted_jobs() == []
    clock[0] += 3
    with pytest.raises(SandboxQueueError, match="lease"):
        queue.renew_lease(first.job_id, "stale")
    with pytest.raises(SandboxQueueError, match="lease"):
        queue.is_cancellation_requested(first.job_id, "stale")
    assert queue.claim_next_job("new") is None  # Expiry does not free a slot.
    [interrupted] = queue.recover_interrupted_jobs()
    assert interrupted.job_id == first.job_id and interrupted.status == "failed"
    assert interrupted.cleanup_status == "unknown" and interrupted.error_code == "interrupted_before_completion"
    assert queue.recover_interrupted_jobs() == [] and queue.claim_next_job("new") is None
    queue.record_verified_cleanup(first.job_id)
    claimed = queue.claim_next_job("new")
    assert claimed is not None and claimed.job_id == second.job_id


@pytest.mark.parametrize("kwargs", [{"max_steps": True}, {"cpus": 9}, {"deadline_seconds": float("nan")}])
def test_invalid_limits_are_rejected(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        SandboxLimits(**kwargs)


def test_duplicate_keys_and_large_task_are_rejected(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / "queue.db")
    job = _request(tmp_path, "invalid")
    with pytest.raises(ValueError, match="JSON"):
        queue.enqueue(replace(job, profile_json='{"version": 1, "version": 2}'))
    with pytest.raises(ValueError, match="task prompt"):
        queue.enqueue(replace(job, task_prompt="a" * (32 * 1024 + 1)))
    assert queue.list_jobs() == []
