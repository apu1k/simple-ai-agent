"""Offline Sandbox approval, persistence, and review integration on local fixtures."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from types import SimpleNamespace

import pytest

from editing import sandbox_job
from llm.providers import PROVIDERS, ProviderConfig
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import parse_profile
from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.gate_c_live import _fixture
from night_shifts.sandbox_excludes import DEFAULT_SENSITIVE_EXCLUDES
from night_shifts.sandbox_queue import SandboxQueue, SandboxQueueError
from night_shifts.sandbox_runner import _verified_preview
from runtime.chat_store import ChatStore
from runtime.conversation_store import ConversationStorage
from runtime.state import ModelSettings
from runtime.wire import public_frame
from tests.runtime_helpers import make_runtime
from tools.system.sandbox import (
    propose_sandbox_job,
    sandbox_cancel,
    sandbox_preview,
    sandbox_review,
    sandbox_status,
)

pytestmark = [
    pytest.mark.skipif(shutil.which('git') is None, reason='Git required'),
    pytest.mark.slow,
    pytest.mark.integration,
]
_CONFIGURED_FIXTURE_KEY = 'sandbox-configured-credential-fixture'


@pytest.fixture
def workspace(tmp_path, monkeypatch, offline_sandbox_broker):
    db = tmp_path / 'operator' / 'queue.sqlite3'
    runs = tmp_path / 'operator' / 'runs'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    monkeypatch.setenv('AI_AGENT_SANDBOX_RUNS_ROOT', str(runs))
    monkeypatch.setenv('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '0')
    monkeypatch.setitem(PROVIDERS, 'fixture', ProviderConfig(
        'fixture', 'Fixture', _CONFIGURED_FIXTURE_KEY, None, 'chat_completions', 'provider-default', False,
    ))
    return _fixture(tmp_path / 'repo'), db, runs


def _commit(repo, name, text):
    (repo / name).write_text(text, encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', '--', name], check=True, timeout=10, capture_output=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                    '-c', 'commit.gpgSign=false', 'commit', '-m', 'Test fixture change'],
                   check=True, timeout=10, capture_output=True)


def _pending(runtime):
    [entry] = public_frame(runtime, 'offline-test')['pending']
    assert entry['kind'] == 'sandbox_job'
    return entry


def _accept(runtime, entry):
    assert 'accepted' in runtime.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    assert not runtime.pending()


def _listed(db):
    return SandboxQueue(db, read_only=True).list_jobs() if db.exists() else []


def _propose(runtime, repo, **kwargs):
    answer = propose_sandbox_job(runtime.state, 'Fix add and run its tests.', repo_path=str(repo), **kwargs)
    assert 'Pending Sandbox job' in answer, answer
    return _pending(runtime)


def test_preview_reject_and_accept_only_exact_review(tmp_path, workspace):
    repo, db, runs = workspace
    rt, _ = make_runtime(tmp_path, persistence_path=tmp_path / 'state.sqlite3')
    try:
        before = (repo / 'calc.py').read_bytes()
        head_oid = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
        exact = build_preview(parse_profile(canonical({'version': 1, 'sources': [{
            'name': 'code', 'kind': 'git', 'path': str(repo), 'access': 'writable', 'revision': head_oid,
            'allow_unpublished': True, 'exclude': DEFAULT_SENSITIVE_EXCLUDES,
        }]})))
        preview = json.loads(sandbox_preview(rt.state, repo_path=repo.name))
        assert preview['preview_sha256'] == exact['preview_sha256']
        assert preview['sources'][0]['files'] == 3 and not preview['sources'][0]['sensitive_name_warnings']
        assert json.loads(sandbox_status()) == {'broker_installed': False, 'jobs': []}
        first = _propose(rt, repo)
        with pytest.raises(ValueError, match='approved through the runtime'):
            rt.state.edit_store.approve(first['id'])
        rt.decide_file_pending(first['id'], accept=False, revision=first['revision'])
        assert not db.exists() and not runs.exists()
        entry = _propose(rt, repo, max_tool_calls=321, compact_trigger_kb=0)
        assert 'fixture / fixture-model' in entry['diff'] and preview['preview_sha256'] in entry['diff']
        assert 'Fix add and run its tests.' in entry['diff'] and 'max_tool_calls=321' in entry['diff']
        assert 'Model settings: defaults' in entry['diff']
        with pytest.raises(ValueError, match='review it again'):
            rt.decide_file_pending(entry['id'], accept=True, revision='stale')
        assert not db.parent.exists()
        _accept(rt, entry)
        with pytest.raises(ValueError, match='no longer pending'):
            rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    finally:
        rt.close()
    [job] = _listed(db)
    frozen = parse_profile(job.request.profile_json.encode('ascii'))
    assert frozen.sources[0].revision == head_oid
    assert job.request.preview_sha256 == exact['preview_sha256'] and job.request.limits.max_tool_calls == 321
    assert job.request.limits.keep_recent_steps == 2
    assert job.request.limits.compact_trigger_bytes == 0 and job.request.review_dir == runs / job.job_id / 'review'
    assert job.request.task_prompt == 'Fix add and run its tests.'
    assert rt.state.edit_store.all()[entry['id']].status == 'applied', rt.snapshot().messages
    assert any(who == 'Approval' and f'Queued Sandbox job {job.job_id}' in msg for who, msg in rt.snapshot().messages)
    status = json.loads(sandbox_status(job.job_id))
    assert status['job']['status'] == 'queued' and job.request.task_prompt not in json.dumps(status)
    assert json.loads(sandbox_cancel(job.job_id))['job']['status'] == 'cancelled'
    assert json.loads(sandbox_cancel(job.job_id))['job']['status'] == 'cancelled'
    assert not runs.exists() and (repo / 'calc.py').read_bytes() == before


def test_drift_and_configured_secret_are_not_queued(tmp_path, workspace):
    repo, db, _ = workspace
    folder = tmp_path / 'mutable-docs'
    folder.mkdir()
    (folder / 'notes.txt').write_text('reviewed version\n', encoding='utf-8')
    profile = tmp_path / 'folder_profile.json'
    profile.write_bytes(canonical({'version': 1, 'sources': [
        {'name': 'docs', 'kind': 'folder', 'path': str(folder), 'access': 'read-only'},
    ]}))
    rt, _ = make_runtime(tmp_path)
    try:
        response = propose_sandbox_job(rt.state, f'Use {_CONFIGURED_FIXTURE_KEY}', repo_path=str(repo))
        assert 'configured credential' in response and _CONFIGURED_FIXTURE_KEY not in response
        assert not rt.pending()
        answer = propose_sandbox_job(rt.state, 'Review notes.', profile_path=str(profile))
        assert 'Pending Sandbox job' in answer, answer
        entry = _pending(rt)
        (folder / 'notes.txt').write_text('drifted after review\n', encoding='utf-8')
        _accept(rt, entry)
    finally:
        rt.close()
    assert not db.exists()
    assert rt.state.edit_store.all()[entry['id']].status == 'rejected'
    assert any('workspace differs from the approved preview' in msg for _, msg in rt.snapshot().messages)


def test_advancing_head_does_not_invalidate_pending_or_queued_git_job(tmp_path, workspace):
    repo, db, _ = workspace
    original_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
    rt, _ = make_runtime(tmp_path)
    try:
        queued_entry = _propose(rt, repo)
        _accept(rt, queued_entry)
        rt._sandbox_worker.join(timeout=10)
        assert not rt._sandbox_worker.is_alive()
        pending_entry = _propose(rt, repo)
        # Advance HEAD with an unrelated commit while one job is queued and one is still pending.
        _commit(repo, 'unrelated.txt', 'committed while another sandbox job was queued\n')
        new_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
        assert new_head != original_head
        _accept(rt, pending_entry)
    finally:
        rt.close()
    jobs = _listed(db)
    assert len(jobs) == 2
    for job in jobs:
        frozen = parse_profile(job.request.profile_json.encode('ascii'))
        assert frozen.sources[0].revision == original_head
        verified = _verified_preview(frozen, job.request.preview_sha256)
        assert verified['sources'][0]['revision'] == original_head


def test_multi_source_sensitive_override_is_explicit_and_digest_bound(tmp_path, workspace, monkeypatch):
    repo, db, _ = workspace
    folder = tmp_path / 'reference'
    folder.mkdir()
    (folder / '.env').write_text('dummy secret for fixture only', encoding='utf-8')
    profile = tmp_path / 'profile.json'
    profile.write_bytes(canonical({'version': 1, 'sources': [
        {'name': 'code', 'kind': 'git', 'path': str(repo), 'access': 'writable', 'allow_unpublished': True},
        {'name': 'docs', 'kind': 'folder', 'path': str(folder), 'access': 'read-only'},
    ]}))
    rt, _ = make_runtime(tmp_path)
    try:
        preview = json.loads(sandbox_preview(rt.state, profile_path=profile.name))
        assert [source['name'] for source in preview['sources']] == ['code', 'docs']
        assert preview['sources'][1]['sensitive_name_warnings'] == ['.env']
        assert 'repo_path only' in sandbox_preview(rt.state, profile_path=profile.name, revision='HEAD')
        assert 'repo_path only' in sandbox_preview(rt.state, profile_path=profile.name, include_default_excludes=True)
        assert 'repo_path only' in propose_sandbox_job(rt.state, 'Review both sources.', profile_path=profile.name,
                                                     include_default_excludes=False)
        assert 'exactly one' in sandbox_preview(rt.state, repo_path=repo.name, profile_path=profile.name)
        with monkeypatch.context() as patch:
            patch.setenv('AI_AGENT_SANDBOX_RUNS_ROOT', str(folder / 'unsafe'))
            assert 'must not overlap' in sandbox_preview(rt.state, profile_path=profile.name)
            patch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(repo / 'unsafe.db'))
            assert 'must not overlap' in sandbox_preview(rt.state, repo_path=repo.name)
        answer = propose_sandbox_job(rt.state, 'Review both sources.', profile_path=profile.name)
        assert 'Credential-like filenames' in answer and not rt.pending()
        answer = propose_sandbox_job(rt.state, 'Review both sources.', profile_path=profile.name,
                                     allow_sensitive_names=True)
        assert 'Pending Sandbox job' in answer
        entry = _pending(rt)
        assert 'WARNING' in entry['diff'] and "'.env'" in entry['diff']
        assert 'dummy secret' not in entry['diff']
        profile.unlink()  # Approval uses the reviewed profile snapshot, never the mutable file.
        _accept(rt, entry)
    finally:
        rt.close()
    [job] = _listed(db)
    frozen = parse_profile(job.request.profile_json.encode('ascii'))
    assert job.request.allow_sensitive_names
    assert _verified_preview(frozen, job.request.preview_sha256, allow_sensitive_names=True)
    with pytest.raises(SandboxQueueError, match='credential-like'):
        _verified_preview(frozen, job.request.preview_sha256)
    (folder / '.env').write_text('different fixture data', encoding='utf-8')
    with pytest.raises(SandboxQueueError, match='differs'):
        _verified_preview(frozen, job.request.preview_sha256, allow_sensitive_names=True)


def test_repo_ignore_defaults_overrides_and_f9_review(tmp_path, workspace):
    repo, db, _ = workspace
    _commit(repo, 'providers.toml', 'placeholder configuration')
    _commit(repo, 'generated.txt', 'generated')
    ignore = repo / '.sandboxignore'
    ignore.write_text('# Checkout policy\ngenerated.txt\n', encoding='utf-8')
    rt, _ = make_runtime(tmp_path)
    try:
        preview = json.loads(sandbox_preview(rt.state, repo_path=repo.name))
        assert preview['total_files'] == 3 and not preview['sources'][0]['sensitive_name_warnings']
        for override in ({'include_default_excludes': False}, {'exclude': ['!providers.toml']}):
            preview = json.loads(sandbox_preview(rt.state, repo_path=repo.name, **override))
            assert preview['total_files'] == 4
            assert preview['sources'][0]['sensitive_name_warnings'] == ['providers.toml']
            assert 'Credential-like filenames' in propose_sandbox_job(rt.state, 'Fix add.', repo_path=repo.name,
                                                                     **override)
        ignore.write_text('generated.txt\n!providers.toml\n', encoding='utf-8')
        assert 'Credential-like filenames' in propose_sandbox_job(rt.state, 'Fix add.', repo_path=repo.name)
        assert not rt.pending() and not db.exists()
        entry = _propose(rt, repo, allow_sensitive_names=True)
        assert 'Exclusions' in entry['diff'] and "'generated.txt', '!providers.toml'" in entry['diff']
        assert "WARNING: 'providers.toml'" in entry['diff'] and 'placeholder configuration' not in entry['diff']
        ignore.unlink()  # The approved excludes come from the proposal snapshot.
        _accept(rt, entry)
    finally:
        rt.close()
    [job] = _listed(db)
    frozen = parse_profile(job.request.profile_json.encode('ascii'))
    assert frozen.sources[0].exclude == (*DEFAULT_SENSITIVE_EXCLUDES, 'generated.txt', '!providers.toml')


@pytest.mark.parametrize('api, url, inherited, overrides, expected, invalid', [
    ('responses', None, {'openai_flex': True, 'openai_reasoning_effort': 'high'},
     {'openai_flex': False, 'reasoning_effort': 'low'}, {'openai_flex': False, 'openai_reasoning_effort': 'low'},
     {'reasoning_effort': 'invalid'}),
    ('anthropic_messages', None, {'anthropic_reasoning_effort': 'medium'},
     {'reasoning_effort': 'max'}, {'anthropic_reasoning_effort': 'max'}, {'reasoning_effort': 'none'}),
    ('gemini_vertex', None, {'gemini_thinking_level': 'low'},
     {'thinking_level': 'high'}, {'gemini_thinking_level': 'high'}, {'reasoning_effort': 'high'}),
    ('chat_completions', 'https://generativelanguage.googleapis.com/v1beta/openai/', {'gemini_thinking_level': 'low'},
     {'thinking_level': 'minimal'}, {'gemini_thinking_level': 'minimal'}, {'openai_flex': False}),
])
def test_worker_settings_inherit_by_target_and_allow_overrides(tmp_path, workspace, monkeypatch,
                                                               api, url, inherited, overrides, expected, invalid):
    repo, db, _ = workspace
    monkeypatch.setitem(PROVIDERS, 'target', ProviderConfig('target', 'Target', None, url, api, 'model', False))
    rt, _ = make_runtime(tmp_path)
    try:
        rt.state.model_settings = ModelSettings(include_diff=True, openai_flex=True, openai_reasoning_effort='high',
                                                anthropic_reasoning_effort='medium', gemini_thinking_level='low')
        assert propose_sandbox_job(rt.state, 'Fix add.', repo_path=repo.name, provider='target', **invalid).startswith(
            'Error: ',
        )
        assert not rt.pending()
        first = _propose(rt, repo, provider='target')
        plan = rt.state.edit_store.all()[first['id']].sandbox_job
        assert plan.model_settings == inherited
        assert 'Model settings: ' + ', '.join(f'{key}={val}' for key, val in inherited.items()) in first['diff']
        rt.decide_file_pending(first['id'], accept=False, revision=first['revision'])
        second = _propose(rt, repo, provider='target', **overrides)
        assert 'Model settings: ' + ', '.join(f'{key}={val}' for key, val in expected.items() if val) in second['diff']
        assert 'openai_flex=False' not in second['diff']
        rt.state.model_settings = ModelSettings()
        _accept(rt, second)
    finally:
        rt.close()
    [job] = _listed(db)
    assert job.request.model_settings == expected


def test_legacy_pending_plan_without_model_settings_or_policy(tmp_path, workspace):
    repo, _, _ = workspace
    state_db = tmp_path / 'state.sqlite3'
    rt, _ = make_runtime(tmp_path, persistence_path=state_db)
    try:
        _propose(rt, repo)
    finally:
        rt.close()
    with closing(sqlite3.connect(state_db)) as conn, conn:
        (payload,) = conn.execute('SELECT payload FROM proposals').fetchone()
        saved = json.loads(payload)
        for key in ('model_settings', 'allowed_write_globs', 'denied_write_globs'):
            del saved['sandbox_job'][key]
        conn.execute('UPDATE proposals SET payload = ?', (json.dumps(saved),))
    rt, _ = make_runtime(tmp_path, persistence_path=state_db)
    try:
        entry = _pending(rt)
        plan = rt.state.edit_store.all()[entry['id']].sandbox_job
        assert plan.model_settings == {} and plan.allowed_write_globs == plan.denied_write_globs == ()
    finally:
        rt.close()


@pytest.mark.parametrize('mode', ['legacy', 'scoped'])
def test_pending_and_claimed_proposals_round_trip(tmp_path, workspace, mode):
    repo, db, _ = workspace
    state_db = tmp_path / 'state.sqlite3'
    identity = 'a' * 32

    def open_runtime():
        if mode == 'legacy':
            return make_runtime(tmp_path, persistence_path=state_db)[0], None
        storage = ConversationStorage(state_db, ChatStore(tmp_path / 'history'))
        return make_runtime(tmp_path, persistence_store=storage.scope(identity))[0], storage

    rt, storage = open_runtime()
    try:
        entry = _propose(rt, repo, openai_flex=True, reasoning_effort='high')
        assert 'Model settings: openai_flex=True, openai_reasoning_effort=high' in entry['diff']
        original = rt.state.edit_store.all()[entry['id']].sandbox_job
    finally:
        rt.close()
        if storage is not None:
            storage.close()
    rt, storage = open_runtime()
    try:
        restored = _pending(rt)
        assert restored['diff'] == entry['diff'] and original is not None
        claimed = rt.state.edit_store.begin_sandbox_job(restored['id'])
        assert claimed.sandbox_job == original
    finally:
        rt.close()
        if storage is not None:
            storage.close()
    rt, storage = open_runtime()
    try:
        assert not rt.pending() and not db.exists()
        assert rt.state.edit_store.all()[entry['id']].status == 'outcome_unknown'
        assert any(original.job_id in msg and 'outcome UNKNOWN' in msg for _, msg in rt.snapshot().messages)
    finally:
        rt.close()
        if storage is not None:
            storage.close()


def test_bounded_review_denies_links_and_reports_cleanup_hold(tmp_path, workspace):
    repo, db, _ = workspace
    rt, _ = make_runtime(tmp_path)
    try:
        _accept(rt, _propose(rt, repo))
    finally:
        rt.close()
    [job] = _listed(db)
    assert not json.loads(sandbox_review(job.job_id))['review_available']
    queue = SandboxQueue(db)
    queue.claim_next_job('review-fixture')
    queue.complete_job(job.job_id, 'review-fixture', status='failed', cleanup_status='unknown',
                       session_status='completed', error_code='vm_cleanup_unconfirmed')
    status = json.loads(sandbox_status())
    assert status['cleanup_hold_job_id'] == job.job_id and f'reconcile --job-id {job.job_id}' in status['note']
    patch_text = '+' + 'a' * 3000
    patch_digest = hashlib.sha256(patch_text.encode()).hexdigest()
    write_review_bundle(job.request.review_dir, job_id=job.job_id, preview_sha256=job.request.preview_sha256,
                        manifest_sha256='a' * 64, guest_hello={},
                        exported={'total_exported_bytes': len(patch_text), 'sources': [
                            {'source': 'code', 'kind': 'git', 'patch': patch_text, 'patch_sha256': patch_digest},
                        ]}, session_output={'final_response': f'A fixture report. {_CONFIGURED_FIXTURE_KEY}'},
                        expected_sources={'code': 'git'})
    review = json.loads(sandbox_review(job.job_id, max_patch_chars=1000))
    assert 'Untrusted' in review['warning'] and review['final_response'] == 'A fixture report. [redacted]'
    [source] = review['sources']
    assert source['patch_truncated'] and source['patch_excerpt'] == patch_text[:1000]
    patch = job.request.review_dir / source['patch_file']
    patch.unlink()
    outside = tmp_path / 'not-an-export.txt'
    outside.write_text('never return this text', encoding='utf-8')
    try:
        patch.symlink_to(outside)
    except OSError:
        os.link(outside, patch)  # Test the same no-follow reader's alternate link guard on Windows.
    response = sandbox_review(job.job_id)
    assert not json.loads(response)['review_available'] and 'never return this text' not in response


def test_queue_migration_defaults_false(tmp_path, workspace):
    repo, db, _ = workspace
    rt, _ = make_runtime(tmp_path)
    try:
        _accept(rt, _propose(rt, repo))
    finally:
        rt.close()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute('ALTER TABLE sandbox_jobs DROP COLUMN allow_sensitive_names')
    assert not _listed(db)[0].request.allow_sensitive_names  # Read-only status works before migration.
    writable = SandboxQueue(db)
    assert not writable.list_jobs()[0].request.allow_sensitive_names


def test_runner_launch_is_requested_only_after_queue_commit(tmp_path, workspace, monkeypatch):
    repo, db, _ = workspace
    attempts = []

    def launch(path):
        [job] = _listed(path)
        attempts.append(job.job_id)
        raise OSError('fixture launch error')

    monkeypatch.setattr(sandbox_job, 'ensure_background_runner', launch)
    rt, _ = make_runtime(tmp_path)
    try:
        entry = _propose(rt, repo)
        assert not attempts and not db.exists()
        _accept(rt, entry)
    finally:
        rt.close()
    [job] = _listed(db)
    assert attempts == [job.job_id]
    assert rt.state.edit_store.all()[entry['id']].status == 'applied'
    assert any('runner launch not confirmed' in msg for _, msg in rt.snapshot().messages)


def test_detached_runner_launch_uses_fixed_entrypoint(tmp_path, monkeypatch):
    from night_shifts import sandbox_runner

    calls = []
    no_window, group = 0x08000000, 512
    process = SimpleNamespace(Popen=lambda *args, **kw: calls.append((args, kw)), DEVNULL=-3,
                              CREATE_NO_WINDOW=no_window, CREATE_NEW_PROCESS_GROUP=group)
    monkeypatch.setattr(sandbox_runner, 'subprocess', process)
    windows = SimpleNamespace(platform='win32', executable='trusted-python')
    monkeypatch.setattr(sandbox_runner, 'sys', windows)
    monkeypatch.setattr(sandbox_job, 'sys', windows)
    db = tmp_path / 'queue.db'
    monkeypatch.setattr(sandbox_job, 'broker_installed', lambda: False)
    monkeypatch.setenv('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '1')
    assert 'not detected' in sandbox_job.ensure_background_runner(db) and not calls
    monkeypatch.setattr(sandbox_job, 'broker_installed', lambda: True)
    monkeypatch.setenv('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '0')
    assert 'disabled' in sandbox_job.ensure_background_runner(db) and not calls
    monkeypatch.setenv('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '1')
    assert 'launch requested' in sandbox_job.ensure_background_runner(db)
    [(args, options)] = calls
    assert args[0] == ['trusted-python', '-E', '-m', 'night_shifts.sandbox_runner', '--db-path', str(db),
                       'serve', '--max-concurrent', '4', '--max-total-memory-mb', '12288',
                       '--max-total-cpus', '8', '--exit-on-cleanup-hold']
    assert options['creationflags'] == no_window | group and options['stdin'] == options['stderr'] == -3

    calls.clear()
    py = tmp_path / 'python.exe'
    pyw = tmp_path / 'pythonw.exe'
    py.write_bytes(b'')
    pyw.write_bytes(b'')
    monkeypatch.setattr(sandbox_runner, 'sys', SimpleNamespace(platform='win32', executable=str(py)))
    assert 'launch requested' in sandbox_job.ensure_background_runner(db)
    [(args, options)] = calls
    assert args[0][0] == str(pyw) and options['creationflags'] == no_window | group


def test_write_scope_is_validated_reviewed_recovered_and_approved(tmp_path, workspace):
    repo, db, _ = workspace
    state_db = tmp_path / 'state.sqlite3'
    rt, _ = make_runtime(tmp_path, persistence_path=state_db)
    try:
        rejected = propose_sandbox_job(rt.state, 'Fix add.', repo_path=repo.name, allowed_write_globs=['../**'])
        assert rejected.startswith('Error:') and not rt.pending() and not db.exists()
        entry = _propose(rt, repo, allowed_write_globs=['**/*.py'], denied_write_globs=['tests/**'])
        assert "Allowed write globs: '**/*.py'" in entry['diff']
        assert "Denied write globs: 'tests/**'" in entry['diff']
    finally:
        rt.close()
    rt, _ = make_runtime(tmp_path, persistence_path=state_db)
    try:
        restored = _pending(rt)
        assert restored['diff'] == entry['diff']
        _accept(rt, restored)
    finally:
        rt.close()
    [job] = _listed(db)
    assert job.request.policy.allowed_write_globs == ('**/*.py',)
    assert job.request.policy.denied_write_globs == ('tests/**',)
