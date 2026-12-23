"""Exercise real Git merges and bounded conflict reports."""
from __future__ import annotations

from dataclasses import replace

import pytest

from night_shifts.sandbox_merge import (
    MergeConflict,
    format_conflict_report,
    merge_job_patches_in_memory,
    try_three_way_merge_patch,
)
from tests.editing.sandbox_fixtures import (
    _BASE,
    _SHARED,
    _edit,
    sandbox_workspace,  # noqa: F401 - register the shared fixture.
)

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def test_three_jobs_merge_sequentially_in_memory(workspace):
    ws = workspace
    first = ws.job('first', 5, b'one')
    second = ws.job('second', 8, b'two', add_file=True)
    third = ws.job('third', 11, b'three')
    ours = _edit(_BASE, 2, b'local')
    ws.shared.write_bytes(ours)
    index = ws.index.read_bytes()

    # No explicit base for the last job: resolve its abbreviated preimage blob.
    result = merge_job_patches_in_memory(ws.repo, [(first.id, ws.base, first.patch), (second.id, ws.base, second.patch),
                                                     (third.id, None, third.patch)])
    expected = _edit(_edit(_edit(ours, 5, b'one'), 8, b'two'), 11, b'three')
    assert result.ok and result.used_three_way and not result.conflicts, result.summary
    assert result.merged_files == {_SHARED: expected, 'other.txt': b'clean addition\n'}
    assert ws.shared.read_bytes() == ours and not (ws.repo / 'other.txt').exists()
    assert ws.index.read_bytes() == index


def test_batch_conflict_identifies_failing_job_and_returns_no_partial_apply(workspace):
    ws = workspace
    first = ws.job('first', 5, b'one')
    second = ws.job('second', 5, b'two')
    result = merge_job_patches_in_memory(ws.repo, [('job-one', ws.base, first.patch), ('job-two', ws.base, second.patch)])
    assert not result.ok and result.used_three_way and not result.merged_files
    assert 'job-two' in result.summary and result.conflicts[0].path == _SHARED
    assert ws.shared.read_bytes() == _BASE


@pytest.mark.parametrize('path', ['../escaped', '.git/config', 'sub/.GiT/index'])
def test_standalone_merge_rejects_unsafe_patch_paths(workspace, path):
    ws = workspace
    patch = f'diff --git a/{path} b/{path}\nnew file mode 100644\n'.encode()
    index = ws.index.read_bytes()
    result = try_three_way_merge_patch(ws.repo, patch)
    assert not result.ok and not result.merged_files
    assert ws.index.read_bytes() == index and ws.shared.read_bytes() == _BASE


def test_standalone_merge_refuses_host_symlinks(workspace, tmp_path):
    ws = workspace
    job = ws.job('link', 8, b'sandbox')
    outside = tmp_path / 'outside.txt'
    outside.write_bytes(_BASE)
    ws.shared.unlink()
    try:
        ws.shared.symlink_to(outside)
    except OSError:
        pytest.skip('Symlink creation is unavailable')
    result = try_three_way_merge_patch(ws.repo, job.patch, base_revision=ws.base)
    assert not result.ok and 'Unsafe' in result.summary
    assert ws.shared.is_symlink() and outside.read_bytes() == _BASE


@pytest.fixture
def conflict():
    return MergeConflict('shared.py', 'base', 'ours', 'theirs',
                         'before\n<<<<<<< ours\nours\n||||||| base\nbase\n=======\ntheirs\n>>>>>>> theirs\nafter\n')


def test_conflict_report_includes_each_file_and_hunk_without_unmerged_context(conflict):
    text = conflict.conflict_text
    second_hunk = text.replace('\nours\n', '\nsecond edit\n')
    crlf = text.replace('\n', '\r\n')
    report = format_conflict_report([
        replace(conflict, conflict_text=text + second_hunk),
        replace(conflict, path='dir/second file.py', conflict_text=crlf),
    ])
    assert report.startswith('Conflicting file: shared.py\n<<<<<<< ours\nours\n')
    assert '\n<<<<<<< ours\nsecond edit\n' in report
    assert '\nConflicting file: dir/second file.py\n<<<<<<< ours\nours\n' in report
    assert report.count('\n||||||| base\nbase\n=======\ntheirs\n>>>>>>> theirs') == 3
    assert 'before' not in report and 'after' not in report and '\r' not in report


def test_conflict_report_truncates_at_a_line_boundary_and_escapes_controls(conflict):
    text = conflict.conflict_text.replace('\nours\n', '\nours\x1b\u202e\n' + 'x' * 9000 + '\n')
    report = format_conflict_report([replace(conflict, conflict_text=text)])
    assert report == ('Conflicting file: shared.py\n<<<<<<< ours\nours\\u001b\\u202e\n'
                      '[Sandbox conflict report truncated]')
    assert len(report) <= 8000


def test_conflict_report_preserves_partial_hunk_and_marks_truncated_source(conflict):
    text = 'before\n<<<<<<< ours\nours\n||||||| ba\n[Sandbox merge excerpt truncated]\n'
    report = format_conflict_report([replace(conflict, conflict_text=text)])
    assert report == ('Conflicting file: shared.py\n<<<<<<< ours\nours\n'
                      '[Sandbox merge excerpt truncated]')


def test_conflict_report_handles_empty_input_and_exact_or_tiny_budgets(conflict):
    full = format_conflict_report([conflict])
    assert format_conflict_report([]) == ''
    assert format_conflict_report([conflict], max_chars=len(full)) == full
    for limit in (1, 30, 36, len(full) - 1):
        bounded = format_conflict_report([conflict], max_chars=limit)
        assert 0 < len(bounded) <= limit and bounded != full
    assert format_conflict_report([conflict], max_chars=0) == ''
