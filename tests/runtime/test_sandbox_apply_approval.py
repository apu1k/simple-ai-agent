"""Offline tests using real Git worktrees, the Sandbox queue and Gate B bundle writer."""

import base64
import hashlib
import json
import shutil
import subprocess
from threading import Event
from types import SimpleNamespace

import pytest

from editing import sandbox_apply
from editing.sandbox_apply import apply_sandbox_apply, prepare_sandbox_apply
from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from runtime.chat_store import ChatStore
from runtime.conversation_store import ConversationStorage
from runtime.service import RuntimeBusyError
from runtime.wire import public_frame
from tests.runtime_helpers import make_runtime
from tools.system.sandbox import propose_sandbox_apply

pytestmark = [
    pytest.mark.skipif(shutil.which('git') is None, reason='Git required'),
    pytest.mark.slow,
    pytest.mark.integration,
]


def _git(root, *args):
    return subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture',
                           '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false',
                           *args], check=True, capture_output=True, timeout=15).stdout


def _write(root, path, data):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(data)


def _blob(path, data):
    return {'path': path, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
            'content_b64': base64.b64encode(data).decode()}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    db = tmp_path / 'queue.sqlite3'
    review = tmp_path / 'job' / 'review'
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(db))
    repo, guest, docs, notes = (tmp_path / name for name in ('repo', 'guest', 'docs', 'notes'))
    repo.mkdir()
    _git(repo, 'init')
    _git(repo, 'config', 'core.autocrlf', 'false')
    for name in ('a.txt', 'b.txt', 'unrelated.txt'):
        _write(repo, name, b'original\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-m', 'baseline')
    head = _git(repo, 'rev-parse', 'HEAD').decode().strip()
    _git(tmp_path, 'clone', '--quiet', '-c', 'core.autocrlf=false', str(repo), str(guest))
    _git(guest, 'config', 'core.autocrlf', 'false')
    for name in ('a.txt', 'b.txt'):
        _write(guest, name, b'sandbox version\n')
    _write(docs, 'guide.md', b'old guide\n')
    _write(docs, 'obsolete.md', b'obsolete\n')
    _write(notes, 'obsolete.md', b'old notes\n')
    queue = SandboxQueue(db)

    def export(*, kinds=('code',), terminal=True, extra_sources=()):
        roots = {'code': repo, 'docs': docs, 'notes': notes}
        expected = {name: 'git' if name == 'code' else 'folder' for name in kinds}
        sources = [{'name': name, 'kind': kind, 'path': str(roots[name]), 'access': 'writable',
                    **({'allow_unpublished': True} if kind == 'git' else {})} for name, kind in expected.items()]
        preview_sha256 = '1' * 64
        job = queue.enqueue(ApprovedSandboxJob(
            profile_json=canonical({'version': 1, 'sources': [*sources, *extra_sources]}).decode(),
            preview_sha256=preview_sha256,
            preview_summary_json=canonical({'sources': [{'name': 'code', 'revision': head}]}).decode(),
            provider='fixture', model='fixture-model', task_prompt='Offline work',
            work_root=review.parent / 'work', review_dir=review,
        ))
        records, total = [], 0
        for name, kind in expected.items():
            if kind == 'git':
                patch = _git(guest, 'diff', '--binary', 'HEAD')
                new_files = [_blob('sub/new.txt', b'new text\n'), _blob('new.bin', b'\xff\x00')]
                records.append({'source': name, 'kind': kind, 'patch': patch.decode(),
                                'patch_sha256': hashlib.sha256(patch).hexdigest(), 'untracked_files': new_files})
                total += len(patch) + sum(item['size'] for item in new_files)
            else:
                changed = [_blob('guide.md', f'new {name}\n'.encode())]
                records.append({'source': name, 'kind': kind, 'changed_files': changed, 'deleted_files': ['obsolete.md']})
                total += sum(item['size'] for item in changed)
        write_review_bundle(review, job_id=job.job_id, preview_sha256=preview_sha256, manifest_sha256='2' * 64,
                            guest_hello={}, exported={'sources': records, 'total_exported_bytes': total},
                            expected_sources=expected)
        if terminal:
            queue.claim_next_job('fixture-runner')
            queue.complete_job(job.job_id, 'fixture-runner', status='completed', cleanup_status='cleaned',
                               session_status='completed')
        return job.job_id

    return SimpleNamespace(repo=repo, guest=guest, review=review, docs=docs, notes=notes, head=head, export=export)


def _propose(runtime, job, **kwargs):
    answer = propose_sandbox_apply(runtime.state, job, **kwargs)
    assert f'for {job} (bundle=' in answer and 'Pending (F9)' in answer and 'Files:' in answer, answer
    [entry] = public_frame(runtime, 'offline-test')['pending']
    assert entry['kind'] == 'sandbox_apply'
    return entry


def _assert_original(ws):
    assert (ws.repo / 'a.txt').read_bytes() == (ws.repo / 'b.txt').read_bytes() == b'original\n'
    assert not (ws.repo / 'new.bin').exists() and not (ws.repo / 'sub').exists()


def test_one_f9_entry_reject_then_apply_without_commit(tmp_path, workspace):
    ws = workspace
    job = ws.export()
    runtime, _ = make_runtime(tmp_path)
    try:
        entry = _propose(runtime, job)
        diff = entry['diff']
        assert '2 M / 2 A / 0 D' in diff and '+++ b/sub/new.txt' in diff and '[binary file, 2 bytes]' in diff
        assert 'M code:a.txt' in diff and 'M code:b.txt' in diff and 'A code:new.bin' in diff
        with pytest.raises(ValueError, match='approved through the runtime'):
            runtime.state.edit_store.approve(entry['id'])
        assert 'Rejected Sandbox apply' in runtime.decide_pending(entry['id'], accept=False)
        _assert_original(ws)
        entry = _propose(runtime, job)
        assert 'accepted' in runtime.decide_pending(entry['id'], accept=True)
        assert not runtime.pending()
    finally:
        runtime.close()
    assert runtime.state.edit_store.get(entry['id']).status == 'applied'
    assert (ws.repo / 'a.txt').read_bytes() == (ws.repo / 'b.txt').read_bytes() == b'sandbox version\n'
    assert (ws.repo / 'sub/new.txt').read_bytes() == b'new text\n'
    assert (ws.repo / 'new.bin').read_bytes() == b'\xff\x00'
    assert _git(ws.repo, 'rev-parse', 'HEAD').decode().strip() == ws.head
    assert _git(ws.repo, 'diff', '--cached') == b''


def test_dirty_checkout_and_head_drift(workspace):
    ws = workspace
    job = ws.export()
    _write(ws.repo, 'new-commit.txt', b'nonconflicting\n')
    _git(ws.repo, 'add', '.')
    _git(ws.repo, 'commit', '-m', 'move HEAD')
    _write(ws.repo, 'unrelated.txt', b'local work\n')
    # Staged variation on a touched path, with a compatible working tree.
    _write(ws.repo, 'b.txt', b'local staged work\n')
    _git(ws.repo, 'add', 'b.txt')
    _write(ws.repo, 'b.txt', b'original\n')
    _, plan, preview = prepare_sandbox_apply(job)
    assert 'HEAD moved' in preview and 'code:b.txt has local uncommitted changes' in preview
    assert 'code:unrelated.txt has local' not in preview
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert (ws.repo / 'a.txt').read_bytes() == b'sandbox version\n'
    assert (ws.repo / 'unrelated.txt').read_bytes() == b'local work\n'
    assert _git(ws.repo, 'show', ':b.txt') == b'local staged work\n'


def test_conflicting_local_edit_after_proposal_touches_nothing(workspace):
    ws = workspace
    job = ws.export()
    _, plan, _ = prepare_sandbox_apply(job)
    _write(ws.repo, 'b.txt', b'conflict\n')
    with pytest.raises(ValueError, match='apply --check'):
        prepare_sandbox_apply(job)
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected' and 'apply --check' in message
    assert (ws.repo / 'b.txt').read_bytes() == b'conflict\n'
    assert (ws.repo / 'a.txt').read_bytes() == b'original\n' and not (ws.repo / 'new.bin').exists()


def test_untracked_overwrite_protection_at_proposal_and_approval(workspace):
    ws = workspace
    job = ws.export()
    _, plan, _ = prepare_sandbox_apply(job)
    _write(ws.repo, 'sub/new.txt', b'host text\n')
    with pytest.raises(ValueError, match='would overwrite'):
        prepare_sandbox_apply(job)
    assert apply_sandbox_apply(plan)[0] == 'rejected'
    assert (ws.repo / 'a.txt').read_bytes() == b'original\n' and not (ws.repo / 'new.bin').exists()
    assert (ws.repo / 'sub/new.txt').read_bytes() == b'host text\n'
    _, plan, preview = prepare_sandbox_apply(job, allow_overwrite=True)
    assert 'WARNING: code:sub/new.txt will overwrite' in preview and '-host text' in preview
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert (ws.repo / 'sub/new.txt').read_bytes() == b'new text\n'


def test_source_and_file_filters(workspace):
    ws = workspace
    job = ws.export(kinds=('code', 'docs', 'notes'), extra_sources=(
        {'name': 'readonly', 'kind': 'folder', 'path': str(ws.guest)},
    ))
    for kwargs, error in [
        ({'sources': ['unknown']}, 'unknown'), ({'sources': ['code', 'code']}, 'duplicate'),
        ({'sources': ['readonly']}, 'non-writable'), ({'sources': []}, 'Nothing to apply'),
        ({'files': ['missing.txt']}, 'not present'), ({'files': ['a.txt', 'code:a.txt']}, 'Duplicate'),
        ({'files': ['guide.md']}, 'Ambiguous'), ({'allow_overwrite': 1}, 'boolean'),
        ({'files': ['../outside']}, 'portably'), ({'files': ['/absolute']}, 'portably'),
        ({'files': ['code:.git/config']}, 'Reserved component'),
    ]:
        with pytest.raises(ValueError, match=error):
            prepare_sandbox_apply(job, **kwargs)
    _, plan, preview = prepare_sandbox_apply(job, sources=['docs', 'code'],
                                             files=['code:sub/new.txt', 'a.txt', 'docs:guide.md'])
    assert plan.sources == ['docs', 'code'] and plan.files == ['code:sub/new.txt', 'a.txt', 'docs:guide.md']
    assert 'b.txt' not in preview and 'new.bin' not in preview and 'Target notes' not in preview
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert (ws.repo / 'a.txt').read_bytes() == b'sandbox version\n'
    assert (ws.repo / 'sub/new.txt').read_bytes() == b'new text\n'
    assert (ws.repo / 'b.txt').read_bytes() == b'original\n' and not (ws.repo / 'new.bin').exists()
    assert (ws.docs / 'guide.md').read_bytes() == b'new docs\n' and (ws.docs / 'obsolete.md').exists()
    assert not (ws.notes / 'guide.md').exists() and (ws.notes / 'obsolete.md').exists()


@pytest.mark.parametrize('kinds', [('docs', 'notes'), ('code', 'docs')])
def test_multi_source_merge(tmp_path, workspace, kinds):
    ws = workspace
    job = ws.export(kinds=kinds)
    runtime, _ = make_runtime(tmp_path)
    try:
        entry = _propose(runtime, job)
        assert 'D docs:obsolete.md' in entry['diff'] and '-obsolete\n' in entry['diff']
        assert '+new docs' in entry['diff'] and '+++ /dev/null' in entry['diff']
        assert f'Target {kinds[0]}' in entry['diff'] and f'Target {kinds[1]}' in entry['diff']
        runtime.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    finally:
        runtime.close()
    assert runtime.state.edit_store.get(entry['id']).status == 'applied'
    assert not (ws.docs / 'obsolete.md').exists() and (ws.docs / 'guide.md').read_bytes() == b'new docs\n'
    if 'code' in kinds:
        assert (ws.repo / 'b.txt').read_bytes() == b'sandbox version\n'
        assert (ws.repo / 'new.bin').exists()
    else:
        assert not (ws.notes / 'obsolete.md').exists() and (ws.notes / 'guide.md').read_bytes() == b'new notes\n'


@pytest.mark.parametrize('target', ['changes.patch', 'untracked/sub/new.txt'])
def test_tampered_selected_payload_rejected_at_f9(tmp_path, workspace, target):
    ws = workspace
    job = ws.export()
    runtime, _ = make_runtime(tmp_path)
    try:
        entry = _propose(runtime, job)
        changed = ws.review / 'sources' / 'code' / target
        changed.write_bytes(changed.read_bytes().replace(b'sandbox', b'tampered') if target.endswith('.patch') else b'altered')
        runtime.decide_pending(entry['id'], accept=True)
    finally:
        runtime.close()
    assert runtime.state.edit_store.get(entry['id']).status == 'rejected'
    assert any('bundle_sha256 mismatch' in msg for _, msg in runtime.snapshot().messages)
    _assert_original(ws)


@pytest.mark.parametrize('header', [
    b'diff --git a/.git/config b/.git/config\nnew file mode 100644\n',
    b'diff --git a/../outside b/../outside\nnew file mode 100644\n',
    b'diff --git a/link b/link\nnew file mode 120000\n',
    b'diff --git a/submodule b/submodule\nnew file mode 160000\n',
    b'diff --git a/a.txt b/a.txt\n--- a/.git/config\n+++ b/a.txt\n@@ -1 +1 @@\n-original\n+other\n',
    (b'diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-original\n+other\n'
     b'--- a/b.txt\n+++ b/b.txt\n@@ -1 +1 @@\n-original\n+other\n'),
])
def test_patch_guards(workspace, header):
    ws = workspace
    job = ws.export()
    (ws.review / 'sources/code/changes.patch').write_bytes(header)
    with pytest.raises(sandbox_apply.SandboxApplyError):
        prepare_sandbox_apply(job)
    _assert_original(ws)


def test_all_destinations_preflight_before_any_mutation(tmp_path, workspace):
    ws = workspace
    job = ws.export(kinds=('code', 'docs'))
    _, plan, _ = prepare_sandbox_apply(job)
    outside = tmp_path / 'outside.md'
    outside.write_bytes(b'do not touch')
    target = ws.docs / 'guide.md'
    target.unlink()
    try:
        target.symlink_to(outside)
    except OSError:
        target.mkdir()
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected' and 'Unsafe' in message
    assert outside.read_bytes() == b'do not touch' and (ws.docs / 'obsolete.md').exists()
    _assert_original(ws)


def test_rename_filter_with_quoted_paths_and_binary_patch(workspace):
    ws = workspace
    filename = 'un café.txt'
    _git(ws.guest, 'mv', 'unrelated.txt', filename)
    _write(ws.guest, 'tracked.bin', b'\x00\xff\x00')
    _git(ws.guest, 'add', 'tracked.bin')
    job = ws.export()
    with pytest.raises(ValueError, match='both paths'):
        prepare_sandbox_apply(job, files=[filename])
    _, plan, diff = prepare_sandbox_apply(job, files=['unrelated.txt', filename, 'tracked.bin'])
    assert 'GIT binary patch' in diff and 'rename from unrelated.txt' in diff
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert not (ws.repo / 'unrelated.txt').exists()
    assert (ws.repo / filename).read_bytes() == b'original\n'
    assert (ws.repo / 'tracked.bin').read_bytes() == b'\x00\xff\x00'
    _assert_original(ws)


def test_unfinished_and_unknown_job(workspace):
    ws = workspace
    job = ws.export(terminal=False)
    with pytest.raises(ValueError, match='finish'):
        prepare_sandbox_apply(job)
    with pytest.raises(ValueError, match='Unknown Sandbox job'):
        prepare_sandbox_apply('unknown')


def test_preview_redacts_and_bounds_diff_keeps_file_list(workspace, monkeypatch):
    ws = workspace
    secret = 'provider-secret-fixture'
    monkeypatch.setattr(sandbox_apply, 'configured_credentials', lambda: (secret,))
    _write(ws.guest, 'a.txt', f'{secret}\n'.encode() + b'huge line\n' * 20000)
    job = ws.export()
    _, plan, diff = prepare_sandbox_apply(job)
    assert secret not in diff and '[redacted]' in diff and 'Preview diff truncated' in diff
    assert 'A code:sub/new.txt' in diff and plan.bundle_sha256 in diff
    assert len(diff.encode()) < 130 * 1024


@pytest.mark.parametrize('mode', ['legacy', 'scoped'])
def test_persistence_round_trip_and_applying_recovery(tmp_path, workspace, mode):
    ws = workspace
    job = ws.export()
    path = tmp_path / 'runtime.sqlite3'

    def open_runtime():
        if mode == 'legacy':
            return make_runtime(tmp_path, persistence_path=path)[0], None
        storage = ConversationStorage(path, ChatStore(tmp_path / 'history'))
        return make_runtime(tmp_path, persistence_store=storage.scope('1' * 32))[0], storage

    runtime, storage = open_runtime()
    try:
        entry = _propose(runtime, job, files=['code:a.txt', 'sub/new.txt'])
        original = runtime.state.edit_store.get(entry['id']).sandbox_apply
    finally:
        runtime.close()
        if storage is not None:
            storage.close()
    runtime, storage = open_runtime()
    try:
        assert runtime.pending()[entry['id']].diff == entry['diff']
        assert runtime.state.edit_store.begin_sandbox_apply(entry['id']).sandbox_apply == original
    finally:
        runtime.close()
        if storage is not None:
            storage.close()
    runtime, storage = open_runtime()
    try:
        edit = runtime.state.edit_store.get(entry['id'])
        assert edit.status == 'outcome_unknown' and edit.sandbox_apply == original and not runtime.pending()
        assert any(job in msg and 'outcome UNKNOWN' in msg for _, msg in runtime.snapshot().messages)
        _assert_original(ws)
    finally:
        runtime.close()
        if storage is not None:
            storage.close()


def test_background_worker_counts_as_active_and_uses_decision_lock(tmp_path, workspace, monkeypatch):
    runtime, _ = make_runtime(tmp_path)
    entered, release = Event(), Event()

    def wait_for_release(_plan, *, installation_root):
        entered.set()
        assert release.wait(timeout=5)
        return 'rejected', 'fixture did not write'

    monkeypatch.setattr('runtime.service.apply_sandbox_apply', wait_for_release)
    try:
        entry = _propose(runtime, workspace.export())
        with runtime._file_decision_lock:
            runtime.decide_pending(entry['id'], accept=True)
            assert not entered.wait(timeout=0.1)
            assert runtime._approval_in_progress()
            with pytest.raises(RuntimeBusyError, match='approval is active'):
                runtime.prepare_restart(0)
        assert entered.wait(timeout=5)
    finally:
        release.set()
        runtime.close()
    _assert_original(workspace)


def test_linked_review_file_rejected_at_approval(tmp_path, workspace):
    ws = workspace
    job = ws.export()
    _, plan, _ = prepare_sandbox_apply(job)
    export = ws.review / 'sources/code/untracked/new.bin'
    outside = tmp_path / 'not-an-export.bin'
    export.rename(outside)   # The bytes still match; only the file identity changed.
    try:
        export.symlink_to(outside)
    except OSError:
        pytest.skip('Symlink creation is not available')
    status, message = apply_sandbox_apply(plan)
    assert status == 'rejected' and 'could not be re-verified' in message
    _assert_original(ws)


def test_unexpected_mid_apply_failure_is_not_reported_as_safe_rejection(workspace, monkeypatch):
    ws = workspace
    _, plan, _ = prepare_sandbox_apply(ws.export())

    def fail(*args, **kwargs):
        raise OSError('fixture write error')

    monkeypatch.setattr(sandbox_apply, '_write', fail)
    status, message = apply_sandbox_apply(plan)
    assert status == 'outcome_unknown' and 'partial changes' in message
    assert (ws.repo / 'a.txt').read_bytes() == b'sandbox version\n'
    assert not (ws.repo / 'new.bin').exists()


@pytest.mark.parametrize('field,value', [('job_id', 'wrong-job'), ('preview_sha256', '0' * 64), ('sources', [])])
def test_summary_must_match_approved_job_and_sources(workspace, field, value):
    ws = workspace
    job = ws.export()
    path = ws.review / 'summary.json'
    summary = json.loads(path.read_text(encoding='utf-8'))
    summary[field] = value
    path.write_text(json.dumps(summary), encoding='utf-8')
    with pytest.raises(ValueError, match='does not match the approved'):
        prepare_sandbox_apply(job)
    _assert_original(ws)


def test_unselected_payload_not_bound_to_the_approval(workspace):
    ws = workspace
    _, plan, _ = prepare_sandbox_apply(ws.export(), files=['a.txt'])
    patch = ws.review / 'sources/code/changes.patch'
    old_patch, unselected = patch.read_bytes().split(b'diff --git a/b.txt', 1)
    patch.write_bytes(old_patch + b'diff --git a/b.txt' + unselected.replace(b'sandbox version', b'changed content'))
    (ws.review / 'sources/code/untracked/new.bin').write_bytes(b'tampered but unselected')
    assert apply_sandbox_apply(plan)[0] == 'applied'
    assert (ws.repo / 'a.txt').read_bytes() == b'sandbox version\n'
    assert (ws.repo / 'b.txt').read_bytes() == b'original\n' and not (ws.repo / 'new.bin').exists()


def test_git_apply_honors_global_autocrlf_for_crlf_host_checkout(workspace, tmp_path, monkeypatch):
    ws = workspace
    job = ws.export()
    global_cfg = tmp_path / 'global.gitconfig'
    global_cfg.write_text('[core]\n\tautocrlf = true\n', encoding='utf-8')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(global_cfg))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    _git(ws.repo, 'config', '--unset', 'core.autocrlf')
    (ws.repo / 'a.txt').write_bytes(b'original\r\n')
    (ws.repo / 'b.txt').write_bytes(b'original\r\n')
    _, plan, _ = prepare_sandbox_apply(job, files=['a.txt'])
    status, _ = apply_sandbox_apply(plan)
    assert status == 'applied'
    assert (ws.repo / 'a.txt').read_bytes() == b'sandbox version\r\n'
    assert (ws.repo / 'b.txt').read_bytes() == b'original\r\n'
