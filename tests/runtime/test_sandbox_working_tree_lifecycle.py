"""F9 -> queue -> real input ISO / guest prep -> checkpoint and F9 apply.

The offline broker substitutes an extracted ISO directory for the mounted DVD
and runs the real guest RPC handler on a local socket, without Hyper-V.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from editing import sandbox_job
from editing.sandbox_apply import (
    SandboxApplyError,
    apply_sandbox_apply,
    prepare_sandbox_apply,
)
from llm.providers import PROVIDERS, ProviderConfig
from night_shifts import sandbox_runner
from night_shifts.gate_b_preview import build_preview
from night_shifts.gate_b_profile import parse_profile
from night_shifts.guest.prepare_workspace import prepare_workspace
from night_shifts.sandbox_checkpoints import load_latest_checkpoint
from night_shifts.sandbox_queue import SandboxQueue
from night_shifts.sandbox_retention import prune_finished_runs
from tests._git_fixtures import init_repo
from tests.night_shifts.test_sandbox_retention import _job
from tests.night_shifts.test_sandbox_runner import FakeBroker
from tests.night_shifts.test_sandbox_working_tree import git, put
from tests.runtime.test_sandbox_job_approval import _accept, _propose
from tests.runtime_helpers import make_runtime
from tools.system.sandbox import propose_sandbox_apply, sandbox_preview

pytestmark = [
    pytest.mark.skipif(shutil.which('git') is None, reason='Git required'),
    pytest.mark.slow,
    pytest.mark.integration,
]

_FILE = 'tracked/ignored.txt'
_HEAD = b''.join(f'line {i:02}\n'.encode() for i in range(20))


def _build_working_job(root):
    init_repo(root / 'repo', {
        _FILE: _HEAD,
        '.gitattributes': b'*.txt text eol=lf\n',
        'tracked/.gitattributes': b'*.txt text eol=crlf\n',
        '.gitignore': b'ignored.txt\n',
        'obsolete.txt': b'delete me\n',
    }, autocrlf=True, force_add=True, message='base')


@pytest.fixture
def working_job(tmp_path, monkeypatch, offline_sandbox_broker, git_templates):
    repo = tmp_path / 'repo'
    git_templates.copy(_build_working_job, repo=repo)
    linked = tmp_path / 'linked'
    git(repo, 'worktree', 'add', '-b', 'feature', str(linked))
    put(linked, 'logs/local.log', b'private runtime\n')
    put(linked, 'scratch.sqlite3', b'private db\n')
    put(linked, '.env.fixture', b'not a secret\n')
    (linked / 'obsolete.txt').unlink()

    db = tmp_path / 'data/queue.sqlite3'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    monkeypatch.setenv('AI_AGENT_SANDBOX_RUNS_ROOT', str(tmp_path / 'data/runs'))
    monkeypatch.setenv('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '0')
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(tmp_path / 'absent.gitconfig'))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setattr(sandbox_runner, 'check_free_disk_bytes', lambda _: (True, 20 * 1024**3))
    monkeypatch.setitem(PROVIDERS, 'fixture', ProviderConfig(
        'fixture', 'Fixture', 'fixture-key', None, 'chat_completions', 'fixture-model', False,
    ))
    runtime, _ = make_runtime(tmp_path)
    try:
        yield runtime, linked, db
    finally:
        runtime.close()


def _approve(runtime, repo, db, **options):
    entry = _propose(runtime, repo, input_mode='working_tree', provider='fixture', memory_mb=4096, **options)
    job_id = runtime.state.edit_store.get(entry['id']).sandbox_job.job_id
    _accept(runtime, entry)
    runtime._sandbox_worker.join(timeout=10)
    job = SandboxQueue(db, read_only=True).get(job_id)
    assert job is not None, runtime.snapshot().messages
    assert job.status == 'queued' and job.request.snapshot_manifest_sha256
    assert job.request.snapshot_dir.is_dir()
    return job


class _ISOBroker(FakeBroker):
    def __init__(self, root: Path, *, barrier: Barrier | None = None):
        super().__init__()
        self.root = root
        self.barrier = barrier
        self.baselines = []

    def start_vm(self, job_id, iso_path, **options):
        import pycdlib

        instance = self.root / job_id
        media = instance / 'iso'
        media.mkdir(parents=True)
        disc = pycdlib.PyCdlib()
        disc.open(str(iso_path))
        try:
            for folder, _, names in disc.walk(rr_path='/'):
                (media / folder.lstrip('/')).mkdir(parents=True, exist_ok=True)
                for name in names:
                    rr_path = f'{folder.rstrip("/")}/{name}'
                    with disc.open_file_from_iso(rr_path=rr_path) as stream:
                        put(media, rr_path.lstrip('/'), stream.read())
        finally:
            disc.close()
        self.ready = prepare_workspace(input_root=media, work_root=instance / 'work',
                                       workspace_root=instance / 'workspace', ready_file=instance / 'ready.json')
        self.ready['read_only_verified'] = True  # Real VM verifies the mount; no mount in this test.
        guest = Path(self.ready['sources'][0]['backing_path'])
        self.baselines.append((self.ready['manifest_sha256'], git(guest, 'show', f'HEAD:{_FILE}')))
        assert git(guest, 'diff', 'HEAD') == b''
        assert not (guest / 'logs').exists() and not (guest / 'scratch.sqlite3').exists()
        assert not (guest / 'obsolete.txt').exists()
        if self.barrier is not None:
            self.barrier.wait(timeout=10)
        return super().start_vm(job_id, iso_path, **options)


def _runner(queue, broker, monkeypatch, factory=None):
    monkeypatch.setattr(sandbox_runner, 'make_gate_c_session', factory or (
        lambda **_: lambda _transport, _hello: {'status': 'completed'}))
    return sandbox_runner.SandboxRunner(queue, broker=broker, client_factory=lambda *_: object(),
                         transport_factory=broker.connect, watcher_factory=None, max_concurrent=2)


def test_f9_dirty_summary_and_preapproval_drift(working_job):
    runtime, repo, db = working_job
    put(repo, _FILE, b'staged but not final\r\n')
    git(repo, 'add', '--', _FILE)
    put(repo, _FILE, b'latest working bytes\r\n')
    put(repo, 'added.txt', b'approved addition\n')
    options = {'input_mode': 'working_tree', 'exclude': ['!.env.fixture']}
    info = json.loads(sandbox_preview(runtime.state, repo_path=str(repo), **options))['sources'][0]
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    assert (info['branch'], info['base_commit'], info['input_mode']) == ('feature', head, 'working_tree')
    assert info['dirty_counts'] == {'modified': 1, 'added': 2, 'deleted': 1}
    assert info['sensitive_name_warnings'] == ['.env.fixture']
    entry = _propose(runtime, repo, provider='fixture', allow_sensitive_names=True, **options)
    assert f"Branch: 'feature' · Base commit: {head} · Snapshot mode: working_tree" in entry['diff']
    assert 'Modified 1 / Added 2 / Deleted 1' in entry['diff'] and "WARNING: '.env.fixture'" in entry['diff']
    put(repo, _FILE, b'changed after review\r\n')
    _accept(runtime, entry)
    runtime._sandbox_worker.join(timeout=10)
    assert runtime.state.edit_store.get(entry['id']).status == 'rejected'
    assert not db.exists() and not (db.parent / 'runs').exists()


def test_approval_rejects_drift_during_staging_and_removes_incomplete_run(working_job, monkeypatch):
    runtime, repo, db = working_job
    put(repo, _FILE, b'approved\r\n')
    entry = _propose(runtime, repo, input_mode='working_tree', provider='fixture')
    job_id = runtime.state.edit_store.get(entry['id']).sandbox_job.job_id
    stage_preview = sandbox_job.stage_preview

    def stage_with_drift(*args):
        put(repo, _FILE, b'modified during approval\r\n')
        return stage_preview(*args)

    monkeypatch.setattr(sandbox_job, 'stage_preview', stage_with_drift)
    _accept(runtime, entry)
    runtime._sandbox_worker.join(timeout=10)
    assert runtime.state.edit_store.get(entry['id']).status == 'rejected'
    assert SandboxQueue(db, read_only=True).get(job_id) is None
    assert not (db.parent / 'runs' / job_id).exists()


def test_two_queued_workers_boot_from_approved_bytes_after_host_edits(working_job, tmp_path, monkeypatch):
    runtime, repo, db = working_job
    frozen = b'dirty baseline\r\n'
    put(repo, _FILE, frozen)
    before_refs = git(repo, 'for-each-ref', 'refs/heads')
    approved = [_approve(runtime, repo, db) for _ in range(2)]
    assert approved[0].request.snapshot_manifest_sha256 == approved[1].request.snapshot_manifest_sha256
    put(repo, _FILE, b'host is already different\n')
    put(repo, 'later.txt', b'not in the approved input\n')
    for job in approved:
        profile = parse_profile(job.request.profile_json.encode('ascii'))
        assert build_preview(profile)['preview_sha256'] != job.request.preview_sha256
        assert (job.request.snapshot_dir / 'workspace/code' / _FILE).read_bytes() == frozen
    queue = SandboxQueue(db)
    barrier = Barrier(2)
    brokers = [_ISOBroker(tmp_path / f'guest-{i}', barrier=barrier) for i in range(2)]
    runners = [_runner(queue, broker, monkeypatch) for broker in brokers]
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda runner: runner._run_once(), runners))
    assert {result.job_id for result in results} == {job.job_id for job in approved}
    assert [(job.status, job.cleanup_status, job.error_code) for job in results] == [('completed', 'cleaned', None)] * 2
    assert all(broker.baselines == [(approved[0].request.snapshot_manifest_sha256, frozen)] for broker in brokers)
    assert git(repo, 'for-each-ref', 'refs/heads') == before_refs


def test_paused_job_replays_on_fresh_guest_from_original_snapshot(working_job, tmp_path, monkeypatch):
    runtime, repo, db = working_job
    frozen = b'dirty baseline\r\nleave LF alone\n'
    changed = b'worker checkpoint\r\nleave LF alone\n'
    put(repo, _FILE, frozen)
    job = _approve(runtime, repo, db)
    queue = SandboxQueue(db)
    broker = _ISOBroker(tmp_path / 'guest')

    def factory(*, initial_checkpoint, on_epoch_checkpoint, **_):
        def session(transport, _hello):
            def rpc(op, **args):
                reply = transport.request_json({'op': op, 'args': {'source': 'code', 'path': _FILE, **args}})
                assert reply['ok'], reply
                return reply['data']

            if initial_checkpoint is None:
                assert rpc('write_file', content=changed.decode())['sha256'] == hashlib.sha256(changed).hexdigest()
                on_epoch_checkpoint({'epoch': 1, 'last_step': 1})
                return {'status': 'paused_quota'}
            assert initial_checkpoint['epoch'] == 1
            assert rpc('read_file')['sha256'] == hashlib.sha256(changed).hexdigest()
            return {'status': 'completed'}

        return session

    runner = _runner(queue, broker, monkeypatch, factory)
    paused = runner.run_once()
    assert (paused.status, paused.cleanup_status, paused.error_code) == ('paused', 'cleaned', None)
    assert load_latest_checkpoint(paused.request.review_dir)['metadata']['epoch'] == 1
    put(repo, _FILE, b'host has unrelated bytes now\n')
    # A resumed job does not need a functioning host checkout at all.
    repo.rename(tmp_path / 'moved-host-checkout')
    assert queue.resume_job(job.job_id).request.snapshot_dir == job.request.snapshot_dir
    resumed = runner.run_once()
    assert (resumed.status, resumed.cleanup_status, resumed.error_code) == ('completed', 'cleaned', None)
    assert broker.baselines == [(job.request.snapshot_manifest_sha256, frozen)] * 2
    patch = (job.request.review_dir / 'sources/code/changes.patch').read_bytes()
    assert b'-dirty baseline\r\n+worker checkpoint\r\n leave LF alone\n' in patch


@pytest.mark.parametrize('scenario', ['clean', 'conflict', 'drift-after-review'])
def test_frozen_crlf_apply_with_tracked_ignored_file(working_job, tmp_path, monkeypatch, scenario):
    runtime, repo, db = working_job
    # Deliberate mix of LF and CRLF, with a dirty baseline which differs from
    # HEAD on the very line the worker will change.
    frozen = _HEAD.replace(b'line 12\n', b'frozen modification\r\n').replace(b'line 04\n', b'line 04\r\n')
    changed = frozen.replace(b'frozen modification\r\n', b'worker edit\r\n')
    put(repo, _FILE, frozen)
    job = _approve(runtime, repo, db)
    broker = _ISOBroker(tmp_path / 'guest')

    def factory(**_):
        def session(transport, _hello):
            assert transport.request_json({'op': 'write_file', 'args': {
                'source': 'code', 'path': _FILE, 'content': changed.decode(),
            }})['ok']
            return {'status': 'completed'}

        return session

    ours = frozen.replace(b'line 04\r\n', b'host edit\r\n')
    overlap = ours.replace(b'frozen modification\r\n', b'overlapping host edit\r\n')
    put(repo, _FILE, overlap if scenario == 'conflict' else ours)
    completed = _runner(SandboxQueue(db), broker, monkeypatch, factory).run_once()
    assert (completed.status, completed.error_code) == ('completed', None)
    assert broker.baselines == [(job.request.snapshot_manifest_sha256, frozen)]
    patch = (completed.request.review_dir / 'sources/code/changes.patch').read_bytes()
    assert b'-frozen modification\r\n+worker edit\r\n' in patch
    head, index = (git(repo, 'rev-parse', 'HEAD'), git(repo, 'ls-files', '--stage'))
    if scenario == 'conflict':
        with pytest.raises(SandboxApplyError, match='Manual resolution required') as error:
            prepare_sandbox_apply(job.job_id)
        assert '||||||| base\nfrozen modification\n' in str(error.value)
        assert (repo / _FILE).read_bytes() == overlap
    elif scenario == 'drift-after-review':
        _, plan, _ = prepare_sandbox_apply(job.job_id)
        put(repo, _FILE, overlap)
        status, message = apply_sandbox_apply(plan)
        assert status == 'rejected' and 'frozen modification' in message
        assert (repo / _FILE).read_bytes() == overlap
    else:
        assert 'Pending (F9)' in propose_sandbox_apply(runtime.state, job.job_id)
        [entry] = runtime.pending().values()
        assert '3-way merged cleanly against the frozen snapshot' in entry.diff
        assert 'accepted' in runtime.decide_pending(entry.id, accept=True)
        runtime._sandbox_apply_worker.join(timeout=10)
        assert runtime.state.edit_store.get(entry.id).status == 'applied', runtime.snapshot().messages
        assert (repo / _FILE).read_bytes() == ours.replace(b'frozen modification\r\n', b'worker edit\r\n')
    assert (git(repo, 'rev-parse', 'HEAD'), git(repo, 'ls-files', '--stage')) == (head, index)


def test_retention_protects_queued_and_paused_frozen_runs(working_job):
    runtime, repo, db = working_job
    jobs = [_approve(runtime, repo, db) for _ in range(3)]
    queue = SandboxQueue(db)
    assert queue.claim_next_job('retention-test').job_id == jobs[0].job_id
    queue.complete_job(jobs[0].job_id, 'retention-test', status='completed', cleanup_status='cleaned',
                       session_status='completed')
    assert queue.claim_next_job('retention-test').job_id == jobs[1].job_id
    queue.pause_job(jobs[1].job_id, 'retention-test', cleanup_status='cleaned', session_status='paused_quota')
    root = jobs[0].request.snapshot_dir.parent.parent
    # Make the frozen completion older than the 32 other finished runs.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('UPDATE sandbox_jobs SET finished_at=1 WHERE job_id=?', (jobs[0].job_id,))
    newer = [_job(queue, root, index) for index in range(1, 33)]
    report = prune_finished_runs(db_path=db, runs_root=root, dry_run=False)
    assert not report.errors
    assert report.pruned_job_ids == (jobs[0].job_id,)
    assert not jobs[0].request.snapshot_dir.exists()
    assert all(run.is_dir() for run in newer)
    assert all((job.request.snapshot_dir / 'sealed.json').exists() for job in jobs[1:])
    with pytest.raises(ValueError, match='requires approved frozen snapshot'):
        queue.enqueue(replace(jobs[2].request, snapshot_manifest_sha256=None), job_id=jobs[2].job_id)


def test_frozen_crlf_create_delete_and_rename_ignore_host_attributes(working_job, tmp_path, monkeypatch):
    runtime, repo, db = working_job
    raw = b'dirty baseline\r\nsecond line\n'
    put(repo, _FILE, raw)
    put(repo, 'remove.txt', b'to remove\r\n')
    job = _approve(runtime, repo, db)
    broker = _ISOBroker(tmp_path / 'guest')

    def factory(**_):
        def session(_transport, _hello):
            guest = Path(broker.ready['sources'][0]['backing_path'])
            git(guest, 'mv', '--', _FILE, 'renamed.txt')
            put(guest, 'added.txt', b'guest LF\nthen CRLF\r\n')
            git(guest, 'add', '--', 'added.txt')
            (guest / 'remove.txt').unlink()
            return {'status': 'completed'}

        return session

    result = _runner(SandboxQueue(db), broker, monkeypatch, factory).run_once()
    assert (result.status, result.error_code) == ('completed', None)
    _, plan, preview = prepare_sandbox_apply(job.job_id)
    assert 'D code:remove.txt' in preview and 'A code:renamed.txt' in preview and 'A code:added.txt' in preview
    status, message = apply_sandbox_apply(plan)
    assert status == 'applied', message
    assert not (repo / 'remove.txt').exists() and not (repo / _FILE).exists()
    assert (repo / 'renamed.txt').read_bytes() == raw
    assert (repo / 'added.txt').read_bytes() == b'guest LF\nthen CRLF\r\n'
