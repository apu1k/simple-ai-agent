from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from night_shifts import sandbox_retention as retention
from night_shifts import sandbox_runner
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from night_shifts.sandbox_retention import PruneReport, prune_finished_runs

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _id(number: int) -> str:
    return f"sbx-{number:032x}"


def _job(queue: SandboxQueue, root: Path, number: int, *, status: str = "completed",
         cleanup: str = "cleaned", on_disk: bool = True) -> Path:
    run = root / _id(number)
    queue.enqueue(ApprovedSandboxJob(
        profile_json="{}", preview_sha256="a" * 64, provider="test", model="test",
        task_prompt="offline test", work_root=run / "work", review_dir=run / "review",
    ), job_id=run.name)
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.execute("UPDATE sandbox_jobs SET status=?, cleanup_status=?, finished_at=? WHERE job_id=?",
                   (status, cleanup, number + 1, run.name))
    if on_disk:
        (run / "review").mkdir(parents=True)
        (run / "review" / "artifact.bin").write_bytes(b"x" * (number + 1))
        (run / "log").write_bytes(b"log")
    return run


def _rows(queue: SandboxQueue) -> list[tuple]:
    with closing(sqlite3.connect(queue.path)) as db:
        return db.execute("SELECT * FROM sandbox_jobs ORDER BY job_id").fetchall()


@pytest.fixture
def sandbox(tmp_path: Path) -> tuple[SandboxQueue, Path]:
    return SandboxQueue(tmp_path / "queue.sqlite3"), tmp_path / "runs"


@pytest.mark.parametrize("keep", [31, 0, -1, 32.0, True, "32"])
def test_rejects_invalid_keep(tmp_path, keep):
    with pytest.raises(ValueError, match="integer >= 32"):
        prune_finished_runs(db_path=tmp_path / "missing.db", runs_root=tmp_path / "runs", keep_finished=keep)


def test_rejects_nonlocal_or_root_path(tmp_path):
    for root in (Path("relative/runs"), Path(tmp_path.anchor), tmp_path / ".." / "runs"):
        with pytest.raises(ValueError, match="absolute local directory"):
            prune_finished_runs(db_path=tmp_path / "missing.db", runs_root=root)


def test_missing_inputs_create_nothing(tmp_path):
    db, root = tmp_path / "missing" / "queue.db", tmp_path / "runs"
    for dry_run in (True, False):
        assert prune_finished_runs(db_path=db, runs_root=root, dry_run=dry_run) == PruneReport(
            dry_run, 32, (), (), (), 0, (),
        )
    assert not list(tmp_path.iterdir())
    root.mkdir()
    assert not prune_finished_runs(db_path=db, runs_root=root, dry_run=False).errors
    assert not db.parent.exists()
    assert not list(root.iterdir())
    queue = SandboxQueue(tmp_path / "existing.db")
    assert not prune_finished_runs(db_path=queue.path, runs_root=root / "missing", dry_run=False).errors
    assert not (root / "missing").exists()


def test_dry_run_and_apply_keep_newest_32_without_touching_audit_rows(sandbox):
    queue, root = sandbox
    for number in range(40):
        _job(queue, root, number, status=("completed", "failed", "cancelled")[number % 3])
    before = _rows(queue)
    kept = tuple(_id(n) for n in range(39, 7, -1))
    pruned = tuple(_id(n) for n in range(7, -1, -1))
    freed = sum(n + 4 for n in range(8))

    report = prune_finished_runs(db_path=queue.path, runs_root=root)
    assert report == PruneReport(True, 32, kept, pruned, (), freed, ())
    assert {path.name for path in root.iterdir()} == {_id(n) for n in range(40)}
    assert _rows(queue) == before

    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False)
    assert report == PruneReport(False, 32, kept, pruned, (), freed, ())
    assert {path.name for path in root.iterdir()} == set(kept)
    for n in range(8, 40):
        assert (root / _id(n) / "review" / "artifact.bin").read_bytes() == b"x" * (n + 1)
    assert len(before) == 40 and _rows(queue) == before
    assert prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False).pruned_job_ids == ()


def test_protects_active_cleanup_held_caller_held_and_unknown_runs(sandbox):
    queue, root = sandbox
    held = [
        _job(queue, root, n, status=status, cleanup=cleanup)
        for n, (status, cleanup) in enumerate([
            ("queued", "cleaned"), ("provisioning", "cleaned"), ("running", "cleaned"),
            ("failed", "unknown"), ("cancelled", "cleanup_failed"), ("failed", "pending"),
        ])
    ]
    unreviewed = _job(queue, root, 6)
    deletable = _job(queue, root, 7)
    for n in range(8, 40):
        _job(queue, root, n)
    unknown = [root / "keep-notes", root / _id(900), root / ("sbx-" + "G" * 32)]
    for folder in unknown:
        folder.mkdir()
        (folder / "sentinel").write_text("untouched")

    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False,
                                 protected_job_ids=iter([unreviewed.name]))
    assert not report.errors
    assert report.pruned_job_ids == (deletable.name,)
    assert set(report.protected_job_ids) == {p.name for p in [*held, unreviewed, *unknown]}
    assert all((p / "log").read_bytes() == b"log" for p in [*held, unreviewed])
    assert all((p / "sentinel").read_text() == "untouched" for p in unknown)
    assert not deletable.exists()


def test_runner_prunes_only_after_completion_and_keeps_protected_runs(sandbox, monkeypatch):
    queue, root = sandbox
    for n in range(35):
        _job(queue, root, n)
    # Pending cleanup already protects the old folder but does not yet prevent a claim.
    held = _job(queue, root, 35, status="failed", cleanup="pending")
    finishing = _job(queue, root, 36, status="queued", cleanup="pending")
    active = _job(queue, root, 37, status="queued", cleanup="pending")
    protected = root / "operator-notes"
    protected.mkdir()
    (protected / "log").write_bytes(b"log")
    runner = sandbox_runner.SandboxRunner(queue, broker=Mock())

    def run_job(job, lease):
        assert job.job_id == finishing.name
        assert all((root / _id(n)).exists() for n in range(35))
        with closing(sqlite3.connect(queue.path)) as db, db:
            db.execute("UPDATE sandbox_jobs SET cleanup_status='unknown' WHERE job_id=?", (held.name,))
        return "completed", "cleaned", "completed", None

    monkeypatch.setattr(runner, "_run_job", run_job)
    completed = runner._run_once()
    assert completed is not None and completed.status == "completed"
    # The just-finished job counts toward the floor. The 4 oldest are removed,
    # while the newer 31 plus the just-finished job survive.
    assert {path.name for path in root.iterdir()} == {
        *(_id(n) for n in range(4, 35)), finishing.name, held.name, active.name, protected.name,
    }
    assert all((path / "log").read_bytes() == b"log" for path in (held, active, protected))
    assert len(_rows(queue)) == 38


def test_runner_retention_failure_cannot_undo_completion(sandbox, monkeypatch):
    queue, root = sandbox
    finishing = _job(queue, root, 1, status="queued", cleanup="pending")
    runner = sandbox_runner.SandboxRunner(queue, broker=Mock())
    monkeypatch.setattr(runner, "_run_job", Mock(return_value=("completed", "cleaned", "completed", None)))
    prune = Mock(side_effect=PermissionError("retention unavailable"))
    monkeypatch.setattr(sandbox_runner, "prune_finished_runs", prune)

    completed = runner._run_once()
    assert completed is not None and completed.status == "completed"
    assert completed == queue.get(finishing.name)
    prune.assert_called_once_with(db_path=queue.path, runs_root=root, keep_finished=32, dry_run=False)


@pytest.mark.parametrize("reason", ["custom_name", "custom_parent", "missing_root", "nonterminal"])
def test_runner_skips_retention_if_not_a_finished_run_at_the_standard_layout(sandbox, monkeypatch, reason):
    queue, root = sandbox
    run = _job(queue, root, 0, status="queued", cleanup="pending", on_disk=reason != "missing_root")
    if reason.startswith("custom"):
        review = run / "custom" if reason == "custom_name" else root / "custom" / "review"
        with closing(sqlite3.connect(queue.path)) as db, db:
            db.execute("UPDATE sandbox_jobs SET review_dir=? WHERE job_id=?", (str(review), run.name))
    if reason == "nonterminal":
        job = queue.get(run.name)
        assert job is not None
        monkeypatch.setattr(queue, "complete_job", Mock(return_value=replace(job, status="running")))
    runner = sandbox_runner.SandboxRunner(queue, broker=Mock())
    monkeypatch.setattr(runner, "_run_job", Mock(return_value=("completed", "cleaned", "completed", None)))
    prune = Mock()
    monkeypatch.setattr(sandbox_runner, "prune_finished_runs", prune)

    assert runner._run_once() is not None
    prune.assert_not_called()


def test_audit_only_rows_do_not_use_disk_retention_slots_and_query_is_not_capped(sandbox):
    queue, root = sandbox
    for n in range(35):
        _job(queue, root, n)
    # These newer rows alone would exhaust the queue's largest list_jobs page.
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.executemany(
            """INSERT INTO sandbox_jobs (job_id, status, cleanup_status, created_at, updated_at, finished_at,
                                          profile_json, preview_sha256, preview_summary_json, provider, model,
                                          task_prompt, limits_json, work_root, review_dir)
               SELECT ?, status, cleanup_status, ?, ?, ?, profile_json, preview_sha256, preview_summary_json,
                      provider, model, task_prompt, limits_json, work_root, ? FROM sandbox_jobs WHERE job_id=?""",
            [(_id(n), n, n, n, str(root / _id(n) / "review"), _id(0)) for n in range(35, 536)],
        )
    report = prune_finished_runs(db_path=queue.path, runs_root=root, keep_finished=33, dry_run=False)
    assert not report.errors
    assert report.pruned_job_ids == (_id(1), _id(0))
    assert report.kept_job_ids == tuple(_id(n) for n in range(34, 1, -1))
    assert len(list(root.iterdir())) == 33


def test_timestamp_fallbacks_and_ties(sandbox):
    queue, root = sandbox
    for n in range(35):
        _job(queue, root, n)
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.executemany("UPDATE sandbox_jobs SET finished_at=?, updated_at=?, created_at=? WHERE job_id=?", [
            (100, 0, 0, _id(0)), (None, 100, 0, _id(1)), (None, 0, 100, _id(2)),
            (4, 999, 999, _id(34)),
        ])
    report = prune_finished_runs(db_path=queue.path, runs_root=root)
    assert not report.errors
    assert report.kept_job_ids[:3] == (_id(2), _id(1), _id(0))
    assert report.pruned_job_ids == (_id(4), _id(34), _id(3))


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


@pytest.mark.parametrize("dry_run", [True, False])
def test_refuses_linked_run_and_link_inside_run(sandbox, tmp_path, dry_run):
    queue, root = sandbox
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_bytes(b"outside data")
    linked_run = _job(queue, root, 0, on_disk=False)
    nested_link_run = _job(queue, root, 1)
    safe_run = _job(queue, root, 2)
    for n in range(3, 35):
        _job(queue, root, n)
    _symlink(linked_run, outside, directory=True)
    _symlink(nested_link_run / "review" / "link", sentinel)

    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=dry_run)
    assert report.pruned_job_ids == (safe_run.name,)
    assert len(report.errors) == 2
    for run in (linked_run, nested_link_run):
        assert run.name in report.protected_job_ids
        assert any(run.name in error and "symlink or reparse point" in error for error in report.errors)
    assert linked_run.is_symlink() and (nested_link_run / "review" / "link").is_symlink()
    assert (nested_link_run / "log").read_bytes() == b"log"
    assert safe_run.exists() == dry_run
    assert sentinel.read_bytes() == b"outside data"


def test_refuses_symlinked_runs_root(sandbox, tmp_path):
    queue, root = sandbox
    oldest = _job(queue, root, 0)
    for n in range(1, 33):
        _job(queue, root, n)
    link = tmp_path / "runs-link"
    _symlink(link, root, directory=True)
    report = prune_finished_runs(db_path=queue.path, runs_root=link, dry_run=False)
    assert report.errors and not report.pruned_job_ids
    assert oldest.is_dir()


def test_refuses_candidate_replaced_by_link_after_preflight(sandbox, tmp_path, monkeypatch):
    queue, root = sandbox
    oldest = _job(queue, root, 0)
    for n in range(1, 33):
        _job(queue, root, n)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "log").write_text("outside data")
    staged_link = tmp_path / "staged-link"
    _symlink(staged_link, outside, directory=True)
    scan = retention._scan

    def swap_after_scan(parent, name, info):
        result = scan(parent, name, info)
        if name == oldest.name:
            oldest.rename(tmp_path / "original")
            staged_link.rename(oldest)
        return result

    monkeypatch.setattr(retention, "_scan", swap_after_scan)
    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False)
    assert not report.pruned_job_ids and report.freed_bytes == 0
    assert len(report.errors) == 1 and "symlink or reparse point" in report.errors[0]
    assert oldest.is_symlink()
    assert (outside / "log").read_text() == "outside data"
    assert (tmp_path / "original" / "log").read_bytes() == b"log"


def test_never_prunes_the_queue_database(tmp_path):
    root = tmp_path / "runs"
    queue = SandboxQueue(root / _id(0) / "queue.db")
    for n in range(34):
        _job(queue, root, n)
    before = _rows(queue)
    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False)
    assert not report.errors
    assert report.pruned_job_ids == (_id(1),)
    assert report.protected_job_ids == (_id(0),)
    assert _rows(queue) == before


def test_locked_entry_reports_error_and_other_candidates_continue(sandbox, monkeypatch):
    queue, root = sandbox
    for n in range(34):
        _job(queue, root, n)
    unlink = os.unlink

    def locked_unlink(path, *, dir_fd=None):
        if Path(path).name == "artifact.bin" and Path(path).is_absolute() and _id(1) in Path(path).parts:
            raise PermissionError("simulated lock")
        if (Path(path).name == "artifact.bin" and dir_fd is not None
                and os.path.samestat(os.fstat(dir_fd), (root / _id(1) / "review").stat())):
            raise PermissionError("simulated lock")
        return unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(retention.os, "unlink", locked_unlink)
    report = prune_finished_runs(db_path=queue.path, runs_root=root, dry_run=False)
    assert report.pruned_job_ids == (_id(0),)
    assert report.freed_bytes == 4
    assert len(report.errors) == 1 and "simulated lock" in report.errors[0] and _id(1) in report.errors[0]
    assert (root / _id(1) / "review" / "artifact.bin").is_file()


def test_cli_defaults_to_dry_run_and_supports_apply(sandbox, monkeypatch):
    queue, root = sandbox
    for n in range(34):
        _job(queue, root, n)
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(queue.path))
    monkeypatch.setenv("AI_AGENT_SANDBOX_RUNS_ROOT", str(root))
    command = [sys.executable, "-m", "night_shifts.sandbox_retention"]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert report["dry_run"] is True and report["pruned_job_ids"] == [_id(1), _id(0)]
    assert (root / _id(0)).is_dir() and (root / _id(1)).is_dir()

    result = subprocess.run([*command, "--db-path", str(queue.path), "--runs-root", str(root),
                             "--keep", "32", "--apply", "--protect-job-id", _id(0)],
                            capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert report["dry_run"] is False and report["pruned_job_ids"] == [_id(1)]
    assert report["protected_job_ids"] == [_id(0)] and not report["errors"]
    assert (root / _id(0)).is_dir() and not (root / _id(1)).exists()

    result = subprocess.run([*command, "--keep", "31", "--apply"], capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "integer >= 32" in result.stderr
