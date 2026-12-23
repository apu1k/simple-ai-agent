"""Offline coverage for 24-hour limits, pause/resume, and real guest checkpoint replay."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from llm.providers import PROVIDERS, ProviderConfig
from night_shifts import sandbox_checkpoints, sandbox_queue, sandbox_runner
from night_shifts.gate_b_runner import GateBRunError
from night_shifts.gate_c_live import _fixture
from night_shifts.guest.worker_daemon import GuestWorkerHandler
from night_shifts.sandbox_checkpoints import (
    WindowsSleepInhibitor,
    check_free_disk_bytes,
    load_latest_checkpoint,
    replay_checkpoint_into_guest,
    save_epoch_checkpoint,
)
from night_shifts.sandbox_queue import SandboxLimits, SandboxQueue, SandboxQueueError
from night_shifts.sandbox_runner import SandboxRunner
from tests.night_shifts.test_sandbox_queue import _scoped_request
from tests.night_shifts.test_sandbox_runner import _SBX, FakeBroker, _enqueue
from tests.runtime_helpers import make_runtime
from tools.system import sandbox

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_requires_git = pytest.mark.skipif(not shutil.which('git'), reason='Git required')


@_requires_git
@pytest.mark.usefixtures('offline_sandbox_broker')
@pytest.mark.parametrize('budget', [{}, {'max_cost_usd': 0}, {'max_cost_usd': 20}])
def test_24h_limits_and_proposal_budget(tmp_path, monkeypatch, budget):
    repo = _fixture(tmp_path / 'repo')
    db = tmp_path / 'queue.db'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    monkeypatch.setenv('AI_AGENT_SANDBOX_RUNS_ROOT', str(tmp_path / 'runs'))
    monkeypatch.setitem(PROVIDERS, 'fixture', ProviderConfig(
        'fixture', 'Fixture', 'placeholder-key', None, 'chat_completions', 'fixture-model', False,
    ))
    runtime, _ = make_runtime(tmp_path)
    try:
        answer = sandbox.propose_sandbox_job(
            runtime.state, 'Fix add.', repo_path=str(repo), provider='fixture', max_steps=2400,
            max_tool_calls=10000, deadline_seconds=86400, keep_recent_steps=0, compact_every_steps=100,
            max_stalled_epochs=50, allow_overlap=False, **budget,
        )
        assert 'Pending Sandbox job' in answer
        [proposal] = runtime.state.edit_store.all().values()
        plan = proposal.sandbox_job
        assert (plan.deadline_seconds, plan.max_steps, plan.max_tool_calls) == (86400, 2400, 10000)
        assert plan.max_cost_usd == (budget.get('max_cost_usd') or 10)
        assert (plan.keep_recent_steps, plan.compact_every_steps, plan.max_stalled_epochs, plan.allow_overlap) == (
            0, 100, 50, False,
        )
        assert f'max_cost_usd={plan.max_cost_usd}' in proposal.diff
        assert not db.exists()
        assert 'accepted' in runtime.decide_pending(proposal.id, accept=True)
    finally:
        runtime.close()
    [job] = SandboxQueue(db).list_jobs()
    assert job.request.limits == SandboxLimits(2400, 10000, 86400, keep_recent_steps=0, memory_mb=3072,
                                               compact_every_steps=100, max_cost_usd=plan.max_cost_usd,
                                               max_stalled_epochs=50, allow_overlap=False)


@pytest.mark.parametrize('key,value', [
    ('deadline_seconds', 86401), ('max_steps', 2401), ('max_tool_calls', 10001), ('keep_recent_steps', -1),
    ('compact_every_steps', 101), ('max_cost_usd', 1001), ('max_cost_usd', float('nan')), ('max_stalled_epochs', 51),
    ('allow_overlap', 1),
])
def test_out_of_range_limits(key, value):
    with pytest.raises(ValueError, match=key):
        SandboxLimits(**{key: value})


@pytest.mark.parametrize('first_overlap,second_overlap', [(True, True), (False, True), (True, False)])
def test_overlap_requires_both_jobs_to_allow_it(tmp_path, first_overlap, second_overlap):
    queue = SandboxQueue(tmp_path / 'queue.db')
    first = queue.enqueue(_scoped_request(tmp_path, 'first', 'src/**', allow_overlap=first_overlap))
    second = queue.enqueue(_scoped_request(tmp_path, 'second', 'src/lib/**', allow_overlap=second_overlap))
    assert queue.claim_next_job('runner', max_concurrent=2).job_id == first.job_id
    claimed = queue.claim_next_job('runner', max_concurrent=2)
    assert (claimed.job_id if claimed else None) == (second.job_id if first_overlap and second_overlap else None)


def test_migrate_legacy_status_constraint_and_limits(tmp_path):
    db = tmp_path / 'queue.db'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript(sandbox_queue._JOBS_SCHEMA.replace("'paused',", '').replace(
            ',\n    resume_count INTEGER NOT NULL DEFAULT 0', '',
        ).replace('    snapshot_manifest_sha256 TEXT,\n', ''))
        conn.execute(
            "INSERT INTO sandbox_jobs(job_id,created_at,updated_at,status,cleanup_status,profile_json,preview_sha256,"
            "preview_summary_json,provider,model,task_prompt,limits_json,work_root,review_dir) "
            "VALUES (?,1,1,'queued','pending','{}',?,'{}','fixture','model','task',?, ?, ?)",
            ('sbx-' + 'a' * 32, '0' * 64, '{"max_steps":48,"keep_recent_steps":4}', str(tmp_path / 'work'),
             str(tmp_path / 'review')),
        )
    [old] = SandboxQueue(db, read_only=True).list_jobs()
    assert old.request.snapshot_dir is None and old.request.snapshot_manifest_sha256 is None
    queue = SandboxQueue(db)
    assert queue.get(old.job_id) == old
    dependent = queue.enqueue(replace(old.request, review_dir=tmp_path / 'dependent', depends_on_job_id=old.job_id))
    queue.claim_next_job('runner')
    queue.renew_lease(old.job_id, 'runner', steps=2400, tool_calls=10000, compactions=2400)
    paused = queue.pause_job(old.job_id, 'runner', cleanup_status='cleaned', session_status='paused_quota')
    assert (paused.status, paused.finished_at, paused.steps, paused.tool_calls) == ('paused', None, 2400, 10000)
    assert queue.claim_next_job('runner') is None
    assert queue.get(dependent.job_id).status == 'queued'
    assert queue.request_cancel(old.job_id).status == 'cancelled'
    assert queue.get(dependent.job_id).status == 'cancelled'


class LocalGuest:
    def __init__(self, **paths: Path):
        self.handler = GuestWorkerHandler({'sources': [
            {'name': name, 'kind': 'git' if name == 'code' else 'folder', 'access': 'writable',
             'backing_path': str(path), 'input_path': str(path.parent / 'base')}
            for name, path in paths.items()
        ]})

    def request_json(self, request, *, timeout_seconds):
        assert timeout_seconds > 0
        return self.handler.handle(request)

    def export(self):
        return self.request_json({'op': 'export_results'}, timeout_seconds=5)['data']


@_requires_git
def test_atomic_checkpoint_write_and_verified_replay(tmp_path, monkeypatch):
    review = tmp_path / 'review'
    first = _fixture(tmp_path / 'first')
    fresh = _fixture(tmp_path / 'fresh')
    (first / 'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
    (first / 'note.txt').write_text('test note\n', encoding='utf-8')
    (first / 'blob.bin').write_bytes(b'\xff\x00\xfe')
    base = tmp_path / 'base'
    base.mkdir()
    (base / 'old').mkdir()
    (base / 'old' / 'file').write_bytes(b'base')
    docs = tmp_path / 'changed-folder'
    docs.mkdir()
    (docs / 'old').write_bytes(b'empty dir replaced with this file')
    fresh_docs = tmp_path / 'fresh-folder'
    shutil.copytree(base, fresh_docs)
    exported = LocalGuest(code=first, docs=docs).export()
    path = save_epoch_checkpoint(review, epoch=1, metadata={'recap': 'done'}, exported=exported)
    assert path == review / 'checkpoints/epoch_0001/checkpoint.json'
    assert (path.parent / 'sources/code/untracked/blob.bin').read_bytes() == b'\xff\x00\xfe'
    assert 'content_b64' not in path.read_text(encoding='utf-8')
    checkpoint = load_latest_checkpoint(review)
    assert checkpoint['metadata'] == {'recap': 'done'}
    guest = LocalGuest(code=fresh, docs=fresh_docs)
    replay_checkpoint_into_guest(guest, checkpoint)
    assert guest.export() == exported
    with pytest.raises(GateBRunError, match='replay command failed'):
        replay_checkpoint_into_guest(guest, checkpoint)  # Not a fresh guest.

    unsafe = guest.export()
    unsafe['sources'][0]['untracked_files'][0]['path'] = '../escape'
    with pytest.raises(GateBRunError, match='exported path'):
        save_epoch_checkpoint(review, epoch=2, metadata={}, exported=unsafe)
    assert load_latest_checkpoint(review) == checkpoint

    original = sandbox_checkpoints.os.replace

    def fail_latest(source, dest):
        if dest.name == 'latest.json':
            raise OSError('simulated pointer commit failure')
        original(source, dest)

    with monkeypatch.context() as patch:
        patch.setattr(sandbox_checkpoints.os, 'replace', fail_latest)
        with pytest.raises(OSError, match='pointer commit'):
            save_epoch_checkpoint(review, epoch=2, metadata={})
    assert load_latest_checkpoint(review) == checkpoint

    (path.parent / 'sources/code/untracked/blob.bin').write_bytes(b'bad')
    with pytest.raises(GateBRunError, match='integrity'):
        load_latest_checkpoint(review)
    for epoch in range(2, 9):
        save_epoch_checkpoint(review, epoch=epoch, metadata={'epoch': epoch})
    assert load_latest_checkpoint(review) == {'epoch': 8, 'metadata': {'epoch': 8}, 'exported': None}
    assert sorted(p.name for p in (review / 'checkpoints').glob('epoch_*')) == [f'epoch_{i:04d}' for i in range(4, 9)]


@_requires_git
@pytest.mark.parametrize('reason', ['paused_quota', 'paused_stall', 'paused_budget', 'paused_disk_low'])
def test_pause_destroy_and_resume_with_checkpoint(tmp_path, monkeypatch, reason):
    db = tmp_path / 'queue.db'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    monkeypatch.setattr('editing.sandbox_job.ensure_background_runner', start_runner := Mock(return_value='runner ready'))
    queue = SandboxQueue(db)
    job_id, host_repo, _ = _enqueue(tmp_path, queue)
    broker = FakeBroker()
    phase = 0
    has_space = True
    monkeypatch.setattr(sandbox_runner, 'check_free_disk_bytes', lambda _: (has_space, 0))
    metadata = {'epoch': 1, 'last_step': 8, 'recap': 'Restored work'}
    expected_saved_metadata = {**metadata, 'wip_ref': {'code': 'refs/ai-agent/wip/epoch-001'}}

    def make_session(*, initial_checkpoint, on_epoch_checkpoint, read_steering_notes, model_name,
                     compact_every_steps, max_cost_usd, max_stalled_epochs, **settings):
        assert model_name == 'gpt-6.2-sol' and (compact_every_steps, max_stalled_epochs) == (16, 3)
        if phase:
            assert (initial_checkpoint, max_cost_usd) == ({**metadata, 'estimated_cost_usd': 0.0}, 12.0)
            assert (settings['max_steps'], settings['deadline_seconds']) == (108, 960)
        else:
            assert initial_checkpoint is None and max_cost_usd == 0

        def session(transport, _hello):
            nonlocal has_space
            if phase:
                notes = read_steering_notes(0)
                assert [note for _, note in notes] == ['Verify the checkpointed calculation.']
                assert read_steering_notes(notes[-1][0]) == []
                receipt = transport.request_json({'op': 'read_file', 'args': {'source': 'code', 'path': 'calc.py'}})
                assert receipt['data']['sha256'] == hashlib.sha256(changed.encode()).hexdigest()
                on_epoch_checkpoint({'epoch': 2, 'last_step': 9})
                return {'status': 'completed'}
            receipt = transport.request_json({'op': 'write_file', 'args': {
                'source': 'code', 'path': 'calc.py', 'content': changed,
            }})
            assert receipt['ok']
            has_space = reason != 'paused_disk_low'
            on_epoch_checkpoint(metadata)
            return {'status': reason}

        return session

    def fresh_guest(n: int) -> None:
        guest = _fixture(tmp_path / f'guest-{n}')
        broker.ready = {'read_only_verified': True, 'sources': [{
            'name': 'code', 'kind': 'git', 'access': 'writable', 'backing_path': str(guest),
        }]}

    changed = 'def add(a, b):\n    return a + b\n'
    monkeypatch.setattr(sandbox_runner, 'make_gate_c_session', make_session)
    runner = SandboxRunner(queue, broker=broker, client_factory=lambda *_: object(), transport_factory=broker.connect,
                           watcher_factory=None)
    fresh_guest(0)
    paused = runner.run_once()
    assert (paused.status, paused.cleanup_status, paused.session_status) == ('paused', 'cleaned', reason)
    assert broker.events == [('start', job_id), ('destroy', _SBX)]
    assert sandbox.safe_review(paused, max_patch_chars=1000)['review_available']
    assert queue.claim_next_job('other') is None
    assert load_latest_checkpoint(paused.request.review_dir)['metadata'] == expected_saved_metadata
    assert 'note' in json.loads(sandbox.sandbox_steer(job_id, 'Verify the checkpointed calculation.'))
    assert 'Error' in sandbox.sandbox_resume(job_id, extra_steps=2400)
    assert queue.get(job_id).status == 'paused'
    resumed = json.loads(sandbox.sandbox_resume(job_id, extra_steps=12, extra_deadline_seconds=60, max_cost_usd=12))
    assert (resumed['job']['status'], resumed['job']['cleanup_status']) == ('queued', 'pending')
    assert resumed['job']['review_dir'] == str(paused.request.review_dir) and resumed['job']['vm_id'] is None
    start_runner.assert_called_once_with(db)

    phase = 1
    has_space = True
    fresh_guest(1)
    result = runner.run_once()
    assert (result.status, result.cleanup_status) == ('completed', 'cleaned')
    assert broker.events == [('start', job_id), ('destroy', _SBX), ('start', f'{job_id}-r1'), ('destroy', _SBX)]
    assert (result.request.review_dir / 'sources/code/changes.patch').is_file()
    assert load_latest_checkpoint(result.request.review_dir)['metadata'] == {
        'epoch': 2,
        'last_step': 9,
        'wip_ref': {'code': 'refs/ai-agent/wip/epoch-002'},
    }
    assert 'return a - b' in (host_repo / 'calc.py').read_text(encoding='utf-8')


@_requires_git
def test_low_disk_before_boot_and_uncertain_resume_reconciliation(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / 'queue.db')
    job_id, _, _ = _enqueue(tmp_path, queue)
    storage = tmp_path / 'vm-drive'
    monkeypatch.setenv('AI_AGENT_SANDBOX_STORAGE_ROOT', str(storage))
    expected_storage = Path(storage.anchor) if sys.platform == 'win32' else storage
    monkeypatch.setattr(sandbox_runner, 'check_free_disk_bytes', lambda path: (path != expected_storage, 0))
    broker = FakeBroker()
    broker.start_unknown = True

    class MinimalClient:
        supports_native_tools = True
        supports_native_tool_outputs = False
        api_type = 'chat_completions'

    client = Mock(return_value=MinimalClient())
    runner = SandboxRunner(queue, broker=broker, client_factory=client, watcher_factory=None)
    paused = runner.run_once()
    assert (paused.status, paused.cleanup_status, paused.session_status) == ('paused', 'cleaned', 'paused_disk_low')
    assert broker.events == [] and not paused.request.review_dir.exists()
    client.assert_not_called()
    queue.resume_job(job_id)
    monkeypatch.setattr(sandbox_runner, 'check_free_disk_bytes', lambda _: (True, 20 * 1024**3))
    failed = runner.run_once()
    assert (failed.status, failed.cleanup_status) == ('failed', 'unknown')
    assert broker.events == [('start', f'{job_id}-r1')]
    with pytest.raises(SandboxQueueError, match='verified cleanup'):
        queue.resume_job(job_id)
    assert runner.reconcile(job_id).cleanup_status == 'cleaned'
    assert broker.events[-1] == ('reconcile', f'{job_id}-r1')


def test_steering_delivered_once_and_only_to_requested_job(tmp_path, monkeypatch):
    db = tmp_path / 'queue.db'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    queue = SandboxQueue(db)
    first = queue.enqueue(_scoped_request(tmp_path, 'first', '**'))
    second = queue.enqueue(_scoped_request(tmp_path, 'second', '**'))
    for message in ('first note', 'second note'):
        reply = json.loads(sandbox.sandbox_steer(first.job_id, message))
        assert reply['note']['job_id'] == first.job_id and message not in json.dumps(reply)
    assert queue.drain_steering_notes(second.job_id) == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(queue.drain_steering_notes, [first.job_id] * 2))
    assert sorted(results) == [[], ['first note', 'second note']]
    for invalid in (' ', 'x' * 4001):
        assert sandbox.sandbox_steer(first.job_id, invalid).startswith('Error:')
    queue.request_cancel(first.job_id)
    with pytest.raises(SandboxQueueError, match='terminal'):
        queue.add_steering_note(first.job_id, 'late note')


def test_disk_floor_and_windows_sleep_inhibition(tmp_path, monkeypatch):
    real = check_free_disk_bytes(tmp_path / 'future', min_free_bytes=0)
    assert real[0] and real[1] >= 0
    monkeypatch.setattr(sandbox_checkpoints.shutil, 'disk_usage', lambda _: SimpleNamespace(free=42))
    assert check_free_disk_bytes(tmp_path) == (False, 42)
    assert check_free_disk_bytes(tmp_path, min_free_bytes=42) == (True, 42)
    with WindowsSleepInhibitor():
        pass
    execution_state = Mock(return_value=0x80000000)
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'platform', 'win32')
        patch.setattr(sandbox_checkpoints.ctypes, 'windll', SimpleNamespace(
            kernel32=SimpleNamespace(SetThreadExecutionState=execution_state),
        ), raising=False)
        with pytest.raises(RuntimeError, match='leave context'), WindowsSleepInhibitor():
            raise RuntimeError('leave context')
        assert [call.args for call in execution_state.call_args_list] == [(0x80000001,), (0x80000000,)]
        patch.setattr(sandbox_checkpoints.ctypes, 'windll', SimpleNamespace())
        with WindowsSleepInhibitor():
            pass
