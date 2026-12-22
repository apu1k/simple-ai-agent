"""Prune local Sandbox run folders without changing the queue audit history."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_profile import PreviewError
from night_shifts.sandbox_queue import SandboxQueue

MIN_KEEP_FINISHED = 32
DEFAULT_KEEP_FINISHED = 32
_JOB_ID = re.compile(r"sbx-[0-9a-f]{32}")
_FINISHED = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True)
class PruneReport:
    dry_run: bool
    keep_finished: int
    kept_job_ids: tuple[str, ...]
    pruned_job_ids: tuple[str, ...]
    protected_job_ids: tuple[str, ...]
    freed_bytes: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class _Entry:
    name: str
    info: os.stat_result
    children: tuple[_Entry, ...] | None  # None means a regular file.


def _check_entry(info: os.stat_result, name: str, *, device: int, directory: bool) -> None:
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"symlink or reparse point: {name!r}")
    check_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not check_type(info.st_mode) or info.st_dev != device:
        raise ValueError(f"unexpected entry type or filesystem boundary: {name!r}")


def _lstat(parent: Directory, name: str) -> os.stat_result:
    if parent.posix_fd is None:
        return os.lstat(parent.path / name)
    return os.lstat(name, dir_fd=parent.posix_fd)


def _verify(parent: Directory, name: str, original: os.stat_result) -> None:
    current = _lstat(parent, name)
    directory = stat.S_ISDIR(original.st_mode)
    _check_entry(current, name, device=original.st_dev, directory=directory)
    if not os.path.samestat(original, current) or (
        not directory and (original.st_size, original.st_mtime_ns) != (current.st_size, current.st_mtime_ns)
    ):
        raise ValueError(f"entry changed during pruning: {name!r}")


@contextmanager
def _open_child(parent: Directory, name: str, original: os.stat_result) -> Iterator[Directory]:
    # Directory.child uses O_NOFOLLOW and dir_fd on POSIX, and a no-reparse
    # handle that denies rename/delete while open on Windows.
    with parent.child(name) as child:
        if child.posix_fd is not None:
            if not os.path.samestat(original, os.fstat(child.posix_fd)):
                raise ValueError(f"directory changed during pruning: {name!r}")
        else:
            _verify(parent, name, original)
        yield child


def _scan(parent: Directory, name: str, info: os.stat_result) -> tuple[_Entry, int]:
    """Preflight the entire tree before removing even one entry."""
    children: list[_Entry] = []
    size = 0
    with _open_child(parent, name, info) as directory:
        for child_name, _ in directory.entries():
            child_info = _lstat(directory, child_name)
            is_dir = stat.S_ISDIR(child_info.st_mode)
            _check_entry(child_info, child_name, device=info.st_dev, directory=is_dir)
            if is_dir:
                child, child_size = _scan(directory, child_name, child_info)
            else:
                if directory.win is not None:
                    # Windows lstat alone does not open all reparse tags no-follow.
                    with directory.win.open(directory.path / child_name, directory=False):
                        _verify(directory, child_name, child_info)
                child, child_size = _Entry(child_name, child_info, None), child_info.st_size
            children.append(child)
            size += child_size
    return _Entry(name, info, tuple(children)), size


def _remove(parent: Directory, entry: _Entry) -> None:
    _verify(parent, entry.name, entry.info)
    target = parent.path / entry.name if parent.posix_fd is None else entry.name
    if entry.children is None:
        # unlink never follows a symlink, even if the final name was just replaced.
        os.unlink(target, dir_fd=parent.posix_fd)
    else:
        with _open_child(parent, entry.name, entry.info) as directory:
            for child in entry.children:
                _remove(directory, child)
        _verify(parent, entry.name, entry.info)
        # Never enumerate or remove entries created after preflight. rmdir fails
        # if the folder is now nonempty; it cannot recurse into a replacement.
        os.rmdir(target, dir_fd=parent.posix_fd)


def prune_finished_runs(
    *, db_path: Path, runs_root: Path, keep_finished: int = DEFAULT_KEEP_FINISHED,
    protected_job_ids: Iterable[str] = (), dry_run: bool = True,
) -> PruneReport:
    """Report or remove older finished, cleaned run folders.

    The queue has no review acknowledgement field. Callers must pass unreviewed
    job IDs in ``protected_job_ids``. Byte counts are logical regular-file sizes
    for whole folders successfully planned or removed, not allocated disk blocks.
    Approval-time snapshots are part of their run folder: queued and paused
    jobs keep them, and finished snapshots count toward the same on-disk floor.
    """
    if type(keep_finished) is not int or keep_finished < MIN_KEEP_FINISHED:
        raise ValueError(f"keep_finished must be an integer >= {MIN_KEEP_FINISHED}")
    if (not runs_root.is_absolute() or len(runs_root.parts) < 2 or ".." in runs_root.parts
            or runs_root.anchor == "//" or (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", runs_root.drive))):
        raise ValueError("runs_root must be an absolute local directory below a drive root")

    kept: list[str] = []
    pruned: list[str] = []
    protected: set[str] = set()
    errors: list[str] = []
    freed = 0
    try:
        root_info = os.lstat(runs_root)
        db_path.stat()
    except FileNotFoundError:
        return PruneReport(dry_run, keep_finished, (), (), (), 0, ())
    except OSError as exc:
        return PruneReport(dry_run, keep_finished, (), (), (), 0, (str(exc),))

    try:
        protected.update(protected_job_ids)
        _check_entry(root_info, str(runs_root), device=root_info.st_dev, directory=True)
        with open_directory(runs_root, allow_dir_writes=True) as root:
            if root.posix_fd is not None and not os.path.samestat(root_info, os.fstat(root.posix_fd)):
                raise ValueError("runs_root changed during validation")
            resolved = runs_root.resolve(strict=True)
            if resolved != runs_root:
                raise ValueError("runs_root must be a canonical directory without links")

            queue = SandboxQueue(db_path, read_only=True)
            # Do not use list_jobs: its bounded page can omit older audit rows.
            with closing(queue._connect()) as db:
                rows = db.execute(
                    "SELECT job_id, status, cleanup_status, finished_at, updated_at, created_at FROM sandbox_jobs"
                ).fetchall()

            entries = dict(root.entries())
            eligible: list[tuple[float, str, os.stat_result]] = []
            known: set[str] = set()
            for row in rows:
                job_id = row["job_id"]
                if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
                    errors.append(f"invalid job ID in queue: {job_id!r}")
                    continue
                known.add(job_id)
                if row["status"] not in _FINISHED or row["cleanup_status"] != "cleaned":
                    protected.add(job_id)
                    continue
                if job_id not in entries:
                    continue  # Audit-only rows do not consume a slot in the on-disk floor.
                candidate = runs_root / job_id
                if candidate.parent != resolved:
                    raise ValueError("candidate is not directly below runs_root")
                if queue.path.is_relative_to(candidate):
                    protected.add(job_id)  # Never delete a database stored inside a run folder.
                try:
                    info = _lstat(root, job_id)
                    _check_entry(info, job_id, device=root_info.st_dev, directory=True)
                    timestamp = row["finished_at"] or row["updated_at"] or row["created_at"]
                    if not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
                        raise ValueError("invalid finish timestamp")
                except (OSError, ValueError) as exc:
                    protected.add(job_id)
                    errors.append(f"{job_id}: {exc}")
                    continue
                eligible.append((timestamp, job_id, info))

            protected.update(name for name, is_dir in entries.items() if is_dir and name not in known)
            eligible.sort(key=lambda run: (run[0], run[1]), reverse=True)
            kept.extend(job_id for _, job_id, _ in eligible[:keep_finished])
            for _, job_id, info in eligible[keep_finished:]:
                if job_id in protected:
                    continue
                try:
                    tree, size = _scan(root, job_id, info)
                    if not dry_run:
                        _remove(root, tree)
                except (OSError, ValueError, PreviewError, RecursionError) as exc:
                    protected.add(job_id)
                    errors.append(f"{job_id}: {exc}")
                    continue
                pruned.append(job_id)
                freed += size
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        errors.append(str(exc))

    return PruneReport(dry_run, keep_finished, tuple(kept), tuple(pruned), tuple(sorted(protected)), freed, tuple(errors))


def main(argv: list[str] | None = None) -> int:
    from editing.sandbox_job import default_runs_root
    from night_shifts.sandbox_runner import default_queue_db_path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path, default=default_queue_db_path())
    parser.add_argument("--runs-root", type=Path, default=default_runs_root())
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP_FINISHED)
    parser.add_argument("--protect-job-id", action="append", default=[], help="Keep this job (repeat for unreviewed runs)")
    parser.add_argument("--apply", action="store_true", help="Delete eligible folders (default: dry run)")
    args = parser.parse_args(argv)
    try:
        report = prune_finished_runs(
            db_path=args.db_path, runs_root=args.runs_root, keep_finished=args.keep,
            protected_job_ids=args.protect_job_id, dry_run=not args.apply,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(asdict(report)))
    return int(bool(report.errors))


if __name__ == "__main__":
    raise SystemExit(main())
