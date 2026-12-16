"""Exercise the Sandbox merge path with real Git patches and a mock resolver."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from editing.sandbox_apply import (
    SandboxApplyError,
    apply_sandbox_apply,
    prepare_sandbox_apply,
)
from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.sandbox_merge import (
    ConflictResolutionError,
    MergeConflict,
    merge_job_patches_in_memory,
    resolve_conflicts_with_llm,
    try_three_way_merge_patch,
)
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue

_SHARED = 'shared notes.txt'
_BASE = b''.join(f'line {i:02}\n'.encode() for i in range(40))


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                           'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false',
                           *args], capture_output=True, check=True, timeout=15).stdout


def _edit(data, line, content):
    return data.replace(f'line {line:02}\n'.encode(), content + b'\n')


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    if shutil.which('git') is None:
        pytest.skip('Git required')
    repo = tmp_path / 'host'
    repo.mkdir()
    _git(repo, 'init')
    _git(repo, 'config', 'core.autocrlf', 'false')
    shared = repo / _SHARED
    shared.write_bytes(_BASE)
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-m', 'baseline')
    base = _git(repo, 'rev-parse', 'HEAD').decode().strip()
    db = tmp_path / 'queue.sqlite3'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    queue = SandboxQueue(db)

    def job(label, line, replacement, *, add_file=False):
        guest = tmp_path / label
        _git(tmp_path, 'clone', '-c', 'core.autocrlf=false', str(repo), str(guest))
        (guest / _SHARED).write_bytes(_edit(_BASE, line, replacement))
        if add_file:
            (guest / 'other.txt').write_bytes(b'clean addition\n')
            _git(guest, 'add', 'other.txt')
        patch = _git(guest, 'diff', '--binary', 'HEAD')
        review = tmp_path / f'review-{label}'
        digest = '1' * 64
        queued = queue.enqueue(ApprovedSandboxJob(
            profile_json=canonical({'version': 1, 'sources': [
                {'name': 'code', 'kind': 'git', 'path': str(repo), 'access': 'writable', 'allow_unpublished': True},
            ]}).decode(),
            preview_sha256=digest,
            preview_summary_json=canonical({'sources': [{'name': 'code', 'revision': base}]}).decode(),
            provider='fixture', model='fixture', task_prompt='Change one line',
            work_root=tmp_path / f'work-{label}', review_dir=review,
        ))
        record = {'source': 'code', 'kind': 'git', 'patch': patch.decode(),
                  'patch_sha256': hashlib.sha256(patch).hexdigest(), 'untracked_files': []}
        write_review_bundle(review, job_id=queued.job_id, preview_sha256=digest, manifest_sha256='2' * 64,
                            guest_hello={}, exported={'sources': [record], 'total_exported_bytes': len(patch)},
                            expected_sources={'code': 'git'})
        queue.claim_next_job('fixture-runner')
        queue.complete_job(queued.job_id, 'fixture-runner', status='completed', cleanup_status='cleaned',
                           session_status='completed')
        return SimpleNamespace(id=queued.job_id, patch=patch, review=review)

    return SimpleNamespace(repo=repo, shared=shared, base=base, job=job, index=repo / '.git' / 'index')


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


def test_approval_rechecks_two_jobs_that_were_both_previewed_before_either_applied(workspace):
    ws = workspace
    first = ws.job('first', 5, b'one')
    second = ws.job('second', 8, b'two')
    _, first_plan, _ = prepare_sandbox_apply(first.id)
    _, second_plan, preview = prepare_sandbox_apply(second.id)
    assert '3-way' not in preview
    assert apply_sandbox_apply(first_plan)[0] == 'applied'
    assert apply_sandbox_apply(second_plan)[0] == 'applied'
    assert ws.shared.read_bytes() == _edit(_edit(_BASE, 5, b'one'), 8, b'two')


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


def test_conflicts_are_reported_and_neither_preview_nor_approval_writes(workspace):
    ws = workspace
    job = ws.job('same-line', 5, b'sandbox version', add_file=True)
    _, plan, _ = prepare_sandbox_apply(job.id)
    ours = _edit(_BASE, 5, b'host version')
    ws.shared.write_bytes(ours)
    index = ws.index.read_bytes()

    result = try_three_way_merge_patch(ws.repo, job.patch, base_revision=ws.base)
    assert not result.ok and result.used_three_way
    [conflict] = result.conflicts
    assert conflict.path == _SHARED
    assert 'line 05' in conflict.base_content and 'host version' in conflict.ours_content
    assert 'sandbox version' in conflict.theirs_content
    assert '<<<<<<< ours' in conflict.conflict_text and '||||||| base' in conflict.conflict_text
    with pytest.raises(SandboxApplyError, match=rf'{_SHARED}.*conflicting hunk'):
        prepare_sandbox_apply(job.id)
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected' and _SHARED in message and 'conflicting hunk' in message
    assert ws.shared.read_bytes() == ours and b'<<<<<<<' not in ws.shared.read_bytes()
    assert not (ws.repo / 'other.txt').exists() and ws.index.read_bytes() == index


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


def test_llm_resolver_receives_only_conflict_text_and_short_task_summaries(conflict):
    resolved = {'shared.py': 'before\nours + theirs\nafter\n'}
    client = Mock()
    client.chat.return_value = json.dumps(resolved)
    assert resolve_conflicts_with_llm([conflict], client=client, task_summary_ours='x' * 2048,
                                      task_summary_theirs='add theirs') == resolved
    args, kwargs = client.chat.call_args
    assert not kwargs  # No tools (or tool choice) are attached.
    [messages] = args
    payload = json.loads(messages[-1]['content'])
    assert payload == {'ours_task': 'x' * 1024, 'theirs_task': 'add theirs',
                       'files': {conflict.path: conflict.conflict_text}}


@pytest.mark.parametrize('response', [
    '{"shared.py":"<<<<<<< ours\\nuntouched"}',
    '{"shared.py":"=======\\nuntouched"}',
    '{"shared.py":">>>>>>> theirs\\nuntouched"}',
    '{"shared.py":"ok","shared.py":"duplicate"}',
    '{"somewhere_else.py":"wrong path"}',
    '{"shared.py":123}',
    '```json\n{"shared.py":"ok"}\n```',
])
def test_llm_resolver_rejects_markers_and_invalid_json(conflict, response):
    client = Mock()
    client.chat.return_value = response
    with pytest.raises(ConflictResolutionError):
        resolve_conflicts_with_llm([conflict], client=client)
