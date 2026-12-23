"""Exercise Sandbox apply preview and approval with real Git patches."""
from __future__ import annotations

import pytest

from editing import sandbox_apply
from editing.sandbox_apply import (
    SandboxApplyError,
    apply_sandbox_apply,
    prepare_sandbox_apply,
)
from night_shifts.sandbox_merge import try_three_way_merge_patch
from tests.editing.sandbox_fixtures import (
    _BASE,
    _SHARED,
    _edit,
    _git,
    sandbox_workspace,  # noqa: F401 - register the shared fixture.
)

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def test_parallel_jobs_merge_at_preview_and_approval(workspace):
    ws = workspace
    first = ws.job('first', 5, b'first job')
    second = ws.job('second', 8, b'second job', add_file=True)
    index = ws.index.read_bytes()
    fast = try_three_way_merge_patch(ws.repo, first.patch, base_revision=ws.base)
    assert fast.ok and not fast.used_three_way and not fast.merged_files and fast.summary == 'clean patch apply'
    _, first_plan, first_preview = prepare_sandbox_apply(first.id)
    assert '3-way' not in first_preview
    assert apply_sandbox_apply(first_plan)[0] == 'applied'

    ours = _edit(_BASE, 5, b'first job')
    assert ws.shared.read_bytes() == ours
    _, second_plan, preview = prepare_sandbox_apply(second.id)
    assert f'3-way merged cleanly: {_SHARED}' in preview
    assert '\n first job\n' in preview and '\n+first job\n' not in preview
    assert '\n-line 08\n+second job\n' in preview
    assert 'A code:other.txt' in preview and '+clean addition' in preview
    assert ws.shared.read_bytes() == ours and not (ws.repo / 'other.txt').exists()
    assert ws.index.read_bytes() == index

    assert apply_sandbox_apply(second_plan)[0] == 'applied'
    assert ws.shared.read_bytes() == _edit(ours, 8, b'second job')
    assert (ws.repo / 'other.txt').read_bytes() == b'clean addition\n'
    assert ws.index.read_bytes() == index
    assert _git(ws.repo, 'rev-parse', 'HEAD').decode().strip() == ws.base


def test_strict_preview_cannot_approve_an_unreviewed_three_way_merge(workspace):
    ws = workspace
    first = ws.job('first', 5, b'one')
    second = ws.job('second', 8, b'two', add_file=True)
    _, first_plan, first_preview = prepare_sandbox_apply(first.id)
    _, stale_plan, stale_preview = prepare_sandbox_apply(second.id)
    assert '3-way' not in first_preview and '3-way' not in stale_preview
    assert apply_sandbox_apply(first_plan)[0] == 'applied'
    ours = _edit(_BASE, 5, b'one')
    index = ws.index.read_bytes()

    status, message = apply_sandbox_apply(stale_plan)
    assert status == 'rejected'
    assert 'host files changed since preview' in message and 'review a new merged F9 proposal' in message
    assert 'No host files were changed' in message
    assert ws.shared.read_bytes() == ours
    assert not (ws.repo / 'other.txt').exists() and ws.index.read_bytes() == index

    _, refreshed_plan, preview = prepare_sandbox_apply(second.id)
    assert refreshed_plan.bundle_sha256 != stale_plan.bundle_sha256
    assert f'3-way merged cleanly: {_SHARED}' in preview
    assert '\n one\n' in preview and '\n+one\n' not in preview  # Job A is already in the preimage.
    assert '\n-line 08\n+two\n' in preview and '+clean addition' in preview
    assert ws.shared.read_bytes() == ours and not (ws.repo / 'other.txt').exists()
    assert apply_sandbox_apply(refreshed_plan)[0] == 'applied'
    assert ws.shared.read_bytes() == _edit(ours, 8, b'two')
    assert (ws.repo / 'other.txt').read_bytes() == b'clean addition\n'
    assert ws.index.read_bytes() == index


def test_retains_crlf_on_host_in_three_way_merge(workspace):
    ws = workspace
    job = ws.job('crlf', 8, b'sandbox')
    ours = _edit(_BASE, 5, b'host')
    _git(ws.repo, 'config', 'core.autocrlf', 'true')
    ws.shared.write_bytes(ours.replace(b'\n', b'\r\n'))
    _, plan, preview = prepare_sandbox_apply(job.id)
    assert f'3-way merged cleanly: {_SHARED}' in preview
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert ws.shared.read_bytes() == _edit(ours, 8, b'sandbox').replace(b'\n', b'\r\n')


@pytest.mark.parametrize('drift', ['host', 'export'])
def test_reviewed_three_way_merge_is_bound_to_approval(workspace, drift):
    ws = workspace
    job = ws.job('pending', 8, b'sandbox', add_file=True)
    ours = _edit(_BASE, 5, b'host')
    ws.shared.write_bytes(ours)
    _, plan, preview = prepare_sandbox_apply(job.id)
    assert '3-way merged cleanly' in preview
    if drift == 'host':
        ours = _edit(ours, 10, b'new local change')
        ws.shared.write_bytes(ours)
    else:
        patch = job.review / 'sources' / 'code' / 'changes.patch'
        patch.write_bytes(job.patch.replace(b'+sandbox\n', b'+tampered\n'))
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected' and 'bundle_sha256 mismatch' in message
    assert ws.shared.read_bytes() == ours and not (ws.repo / 'other.txt').exists()


def test_conflicts_are_reported_and_neither_preview_nor_approval_writes(workspace, monkeypatch):
    ws = workspace
    secret = 'fixture-key-must-not-leak'
    monkeypatch.setattr(sandbox_apply, 'configured_credentials', lambda: (secret,))
    job = ws.job('same-line', 5, b'sandbox version', add_file=True)
    _, plan, _ = prepare_sandbox_apply(job.id)
    ours = _edit(_BASE, 5, f'host version {secret}'.encode())
    ws.shared.write_bytes(ours)
    index = ws.index.read_bytes()

    result = try_three_way_merge_patch(ws.repo, job.patch, base_revision=ws.base)
    assert not result.ok and result.used_three_way
    [conflict] = result.conflicts
    assert conflict.path == _SHARED
    assert 'line 05' in conflict.base_content and 'host version' in conflict.ours_content
    assert 'sandbox version' in conflict.theirs_content
    assert '<<<<<<< ours' in conflict.conflict_text and '||||||| base' in conflict.conflict_text
    with pytest.raises(SandboxApplyError, match='Manual resolution required') as exc:
        prepare_sandbox_apply(job.id)
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected'
    for report in (str(exc.value), message):
        assert f'Conflicting file: {_SHARED}' in report
        assert ('<<<<<<< ours\nhost version [redacted]\n||||||| base\nline 05\n'
                '=======\nsandbox version\n>>>>>>> theirs') in report
        assert '>>>>>>> theirs' in report.splitlines()
        assert secret not in report and 'line 39' not in report
    assert ws.shared.read_bytes() == ours and b'<<<<<<<' not in ws.shared.read_bytes()
    assert not (ws.repo / 'other.txt').exists() and ws.index.read_bytes() == index
