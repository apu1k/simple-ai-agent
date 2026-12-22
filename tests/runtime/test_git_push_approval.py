"""Explicit push reviews against disposable repositories; no network access."""
import json
from contextlib import ExitStack, closing, contextmanager

import pytest

from core.tool_registry import registry
from editing.model import GitPushPlan
from llm.schema import tool_spec_to_openai_function
from runtime.chat_store import ChatStore
from runtime.conversation_store import ConversationStorage
from runtime.wire import public_frame
from tests.runtime import test_git_commit_approval
from tests.runtime_helpers import make_runtime
from tools.system.git_push import propose_git_push

pytestmark = test_git_commit_approval.pytestmark
git = test_git_commit_approval.git
repositories = test_git_commit_approval.repositories


def commit_change(repo, message='Publish selected change'):
    (repo / 'selected.txt').write_text(message + '\n', encoding='utf-8')
    git(repo, 'add', 'selected.txt')
    git(repo, 'commit', '-m', message)
    return git(repo, 'rev-parse', 'HEAD')


def accept(rt, entry):
    assert 'accepted' in rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])


def test_push_tool_schema_requires_only_repo_path():
    spec = registry.get('propose_git_push')
    assert spec.function is propose_git_push
    schema = tool_spec_to_openai_function(spec)['function']['parameters']
    assert schema['required'] == ['repo_path']
    assert schema['properties']['remote']['type'] == schema['properties']['branch']['type'] == 'string'


def test_f9_review_and_approval_push_pinned_commit_from_linked_worktree(tmp_path, repositories):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    worktree = tmp_path / 'linked checkout'
    git(repo, 'worktree', 'add', '--track', '-b', 'feature/publish', str(worktree), 'origin/main')
    subdir = worktree / 'subdir'
    subdir.mkdir()
    first = commit_change(worktree, 'First local change')
    tip = commit_change(worktree)
    git(worktree, 'branch', tip, base)  # A hex-looking ref must not replace the reviewed OID.
    git(worktree, 'tag', '-a', 'local-tag', '-m', 'Do not push the tag')
    git(worktree, 'config', 'push.followTags', 'true')
    (worktree / 'other.txt').write_bytes(b'not committed\n')
    git(worktree, 'add', 'other.txt')

    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        rt.set_auto_apply_mode('all_safe')
        response = propose_git_push(rt.state, str(subdir))
        assert 'Pending Git push' in response and 'Nothing has been pushed' in response
        [entry] = public_frame(rt, 'server')['pending']
        assert entry['kind'] == 'git_push' and entry['path'] == str(worktree)
        for text in ('approval will push to the remote', f'Repository: {worktree}', 'refs/heads/feature/publish',
                     f'Pinned commit: {tip}', 'origin → refs/heads/main', f'{first} First local change',
                     f'{tip} Publish selected change', 'Diffstat', 'selected.txt', '1 file changed'):
            assert text in entry['diff']
        assert 'other.txt' not in entry['diff'] and 'git_push' not in entry
        assert git(remote, 'rev-parse', 'main') == base
        with pytest.raises(ValueError, match='through the runtime'):
            rt.state.edit_store.approve(entry['id'])
        with pytest.raises(ValueError, match='review it again'):
            rt.decide_file_pending(entry['id'], accept=True, revision='stale')
        accept(rt, entry)
        with pytest.raises(ValueError, match='no longer pending'):
            rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    assert rt.state.edit_store.get(entry['id']).status == 'applied', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'main') == tip
    assert git(remote, 'for-each-ref', '--format=%(refname)') == 'refs/heads/main'
    assert git(worktree, 'diff', '--cached', '--name-only') == 'other.txt'


def test_missing_upstream_requires_explicit_remote_and_branch(tmp_path, repositories):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'switch', '--no-track', '-c', 'publish')
    tip = commit_change(repo)
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        assert 'No configured upstream remote' in propose_git_push(rt.state, repo.name)
        assert 'No configured upstream branch' in propose_git_push(rt.state, repo.name, remote='origin')
        assert not rt.pending()
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name, remote='origin', branch='release/test')
        [entry] = public_frame(rt, 'server')['pending']
        assert 'origin → refs/heads/release/test' in entry['diff']
        assert 'No local tracking ref' in entry['diff']
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'applied', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'refs/heads/release/test') == tip
    assert git(remote, 'rev-parse', 'main') == base


def test_push_defaults_use_configured_upstream_even_without_local_fetch_mapping(tmp_path, repositories):
    repo, remote = repositories
    base = git(remote, 'rev-parse', 'main')
    tip = commit_change(repo)
    git(repo, 'remote', 'rename', 'origin', '_publish')
    git(repo, 'config', '--unset-all', 'remote._publish.fetch')
    git(repo, 'config', 'branch.main.merge', 'refs/heads/release')
    git(repo, 'config', '--add', 'branch.main.merge', 'refs/heads/other')
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name)
        [entry] = public_frame(rt, 'server')['pending']
        assert '_publish → refs/heads/release' in entry['diff']
        assert 'No local tracking ref' in entry['diff']
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'applied', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'release') == tip
    assert git(remote, 'rev-parse', 'main') == base


def test_push_rejects_multiple_push_urls_at_proposal_and_approval(tmp_path, repositories):
    repo, remote = repositories
    base = git(remote, 'rev-parse', 'main')
    commit_change(repo)
    git(repo, 'config', 'remote.origin.pushurl', remote.as_posix())
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name)
        [entry] = public_frame(rt, 'server')['pending']
        git(repo, 'config', '--add', 'remote.origin.pushurl', (tmp_path / 'other.git').as_posix())
        assert 'exactly one printable push URL' in propose_git_push(rt.state, repo.name)
        assert len(rt.pending()) == 1
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'rejected'
    assert git(remote, 'rev-parse', 'main') == base


@pytest.mark.parametrize('change', ['head', 'branch', 'detached', 'url', 'reject'])
def test_reviewed_push_does_not_run_after_drift_or_rejection(tmp_path, repositories, change):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    tip = commit_change(repo)
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name)
        [entry] = public_frame(rt, 'server')['pending']
        if change == 'head':
            assert commit_change(repo, 'Changed after review') != tip
        elif change == 'branch':
            git(repo, 'switch', '-c', 'other')
        elif change == 'detached':
            git(repo, 'switch', '--detach')
            assert 'not detached HEAD' in propose_git_push(rt.state, repo.name, 'origin', 'main')
        elif change == 'url':
            git(repo, 'remote', 'set-url', '--push', 'origin', str(tmp_path / 'other.git'))
        rt.decide_file_pending(entry['id'], accept=change != 'reject', revision=entry['revision'])
    assert rt.state.edit_store.get(entry['id']).status == 'rejected', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'main') == base
    reason = {'url': 'Push destination changed', 'detached': 'not detached HEAD', 'reject': 'Rejected Git push'}
    assert any(reason.get(change, 'Branch or HEAD changed') in msg for _, msg in rt.snapshot().messages)


@pytest.mark.parametrize('style', ['absolute', 'relative', 'file_url', 'escaped_file_url', 'suffix', 'push_rewrite'])
def test_local_push_destination_protected_at_proposal_and_approval(tmp_path, repositories, style):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    commit_change(repo)
    if style == 'escaped_file_url':
        remote = remote.rename(tmp_path / 'remote #1.git')
    url = {
        'absolute': remote.as_posix(),
        'relative': f'../{remote.name}',
        'file_url': remote.as_uri(),
        'escaped_file_url': remote.as_uri(),
        'suffix': remote.with_suffix('').as_posix(),
        'push_rewrite': 'fixture:remote.git',
    }[style]
    if style == 'push_rewrite':
        git(repo, 'config', f'url.{tmp_path.as_posix()}/.pushInsteadOf', 'fixture:')
        git(repo, 'remote', 'set-url', 'origin', url)
    else:
        git(repo, 'remote', 'set-url', '--push', 'origin', url)
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        rt.state.installation_root = remote
        assert 'Live runtime is protected' in propose_git_push(rt.state, repo.name)
        assert not rt.pending()
        rt.state.installation_root = None
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name)
        [entry] = public_frame(rt, 'server')['pending']
        rt.state.installation_root = remote
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'rejected'
    assert any('Live runtime is protected' in msg for _, msg in rt.snapshot().messages)
    assert git(remote, 'rev-parse', 'main') == base


@pytest.mark.parametrize('remote, branch', [('--mirror', 'main'), ('https://user:secret@example.invalid/repo', 'main'),
                                           ('unknown', 'main'), ('origin', '-main'), ('origin', 'refs/tags/v1'),
                                           ('origin', 'main:refs/heads/other'), ('origin', 'bad branch')])
def test_invalid_remote_and_ref_rejected_without_echo(tmp_path, repositories, remote, branch):
    repo, _ = repositories
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        result = propose_git_push(rt.state, repo.name, remote, branch)
        assert result.startswith('Error:') and 'secret' not in result
        assert not rt.pending()


def test_failed_push_does_not_expose_url_credentials(tmp_path, repositories):
    repo, _ = repositories
    missing = (tmp_path / 'missing.git').as_uri().replace('file://', 'file://fixture:private-password@fixture')
    git(repo, 'remote', 'set-url', '--push', 'origin', missing)
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        result = propose_git_push(rt.state, repo.name)
        assert 'Pending Git push' in result and 'private-password' not in result
        frame = public_frame(rt, 'server')
        assert 'private-password' not in json.dumps(frame)
        [entry] = frame['pending']
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'outcome_unknown'
    assert 'private-password' not in str(rt.snapshot().messages)


def test_push_never_rewrites_remote_history_even_with_mirror_config(tmp_path, repositories):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    remote_tip = commit_change(repo, 'Remote change')
    git(repo, 'push', 'origin', 'main')
    git(repo, 'reset', '--hard', base)
    commit_change(repo, 'Divergent local change')
    git(repo, 'config', 'remote.origin.mirror', 'true')
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        assert 'Pending Git push' in propose_git_push(rt.state, repo.name)
        [entry] = public_frame(rt, 'server')['pending']
        accept(rt, entry)
    assert rt.state.edit_store.get(entry['id']).status == 'outcome_unknown'
    assert git(remote, 'rev-parse', 'main') == remote_tip
    assert git(remote, 'for-each-ref', '--format=%(refname)') == 'refs/heads/main'


@pytest.mark.parametrize('backend', ['legacy', 'multi_chat'])
def test_pending_push_plan_and_review_survive_restart(tmp_path, repositories, backend):
    repo, remote = repositories
    db = tmp_path / 'runtime.sqlite3'
    base = git(remote, 'rev-parse', 'main')
    tip = commit_change(repo)

    @contextmanager
    def runtime():
        with ExitStack() as stack:
            options = {'persistence_path': db}
            if backend == 'multi_chat':
                storage = stack.enter_context(closing(ConversationStorage(db, ChatStore(tmp_path / 'history'))))
                options = {'persistence_store': storage.scope('a' * 32)}
            rt, _ = make_runtime(tmp_path, **options)
            yield stack.enter_context(closing(rt))

    with runtime() as first:
        assert 'Pending Git push' in propose_git_push(first.state, repo.name)
        [entry] = public_frame(first, 'server')['pending']
        plan = first.pending()[entry['id']].git_push
    assert git(remote, 'rev-parse', 'main') == base
    with runtime() as restored:
        [pending] = public_frame(restored, 'server')['pending']
        assert pending == entry
        restored_plan = restored.pending()[entry['id']].git_push
        assert isinstance(restored_plan, GitPushPlan) and restored_plan == plan
        accept(restored, pending)
    assert git(remote, 'rev-parse', 'main') == tip
    with runtime() as again:
        assert not again.pending()
        assert again.state.edit_store.get(entry['id']).status == 'applied'
