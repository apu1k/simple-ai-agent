"""Shared real-Git fixtures for Sandbox merge and apply tests."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from tests._git_fixtures import init_repo, repoint_origin, template_git

_SHARED = 'shared notes.txt'
_BASE = b''.join(f'line {i:02}\n'.encode() for i in range(40))


def _git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c',
                           'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false',
                           *args], capture_output=True, check=True, timeout=15).stdout


def _edit(data, line, content):
    return data.replace(f'line {line:02}\n'.encode(), content + b'\n')


def _build_workspace(root):
    host = root / 'host'
    base = init_repo(host, {_SHARED: _BASE}, branch=None, message='baseline')
    template_git(root, 'clone', '-c', 'core.autocrlf=false', str(host), str(root / 'guest'))
    return base


@pytest.fixture(name='workspace')
def sandbox_workspace(tmp_path, monkeypatch, git_templates):
    if shutil.which('git') is None:
        pytest.skip('Git required')
    repo = tmp_path / 'host'
    base = git_templates.copy(_build_workspace, host=repo)
    shared = repo / _SHARED
    db = tmp_path / 'queue.sqlite3'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    queue = SandboxQueue(db)

    def job(label, line, replacement, *, add_file=False):
        guest = tmp_path / label
        git_templates.copy(_build_workspace, guest=guest)
        repoint_origin(guest, repo)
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
