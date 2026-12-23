"""Approval integration on disposable local repositories; no network or UAC."""
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import closing

import pytest

from editing.git_commit import (
    MAX_FILES,
    MAX_REVIEW_BYTES,
    GitError,
    _chunk_paths,
    apply_commit,
    prepare_commit,
)
from runtime.wire import public_frame
from safety import SafetyConfig
from tests._git_fixtures import (
    FIXTURE_IDENTITY,
    init_repo,
    repoint_origin,
    template_git,
)
from tests.runtime_helpers import make_runtime
from tools.system.git_commit import propose_git_commit

pytestmark = [
    pytest.mark.skipif(shutil.which('git') is None, reason='Git required'),
    pytest.mark.slow,
    pytest.mark.integration,
]


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True, timeout=10).strip()


def _build_repositories(root):
    repo, bare = root / 'repo', root / 'bare'
    files = dict.fromkeys(('selected.txt', 'other.txt', 'deleted.txt'), b'base\n')
    init_repo(repo, files)
    name, email = FIXTURE_IDENTITY
    template_git(repo, 'config', 'user.name', name)
    template_git(repo, 'config', 'user.email', email)
    template_git(repo, 'config', 'commit.gpgSign', 'false')
    bare.mkdir()
    template_git(bare, 'init', '--template=', '--bare', '-b', 'main')
    template_git(repo, 'remote', 'add', 'origin', bare.as_posix())
    template_git(repo, 'push', '-u', 'origin', 'main')


@pytest.fixture
def repositories(tmp_path, monkeypatch, git_templates):
    # Never inherit an operator's auto-apply preference or write safety state to the checkout.
    monkeypatch.setenv('AI_AGENT_SAFETY_DB', str(tmp_path / 'incidents.sqlite3'))
    monkeypatch.setattr('runtime.head_safety.safety.load_safety_config', SafetyConfig)
    for name in os.environ:
        if name.upper().startswith('GIT_'):
            monkeypatch.delenv(name)
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    repo, bare = tmp_path / 'work tree', tmp_path / 'remote.git'
    git_templates.copy(_build_repositories, repo=repo, bare=bare)
    repoint_origin(repo, bare)
    return repo, bare


def test_pending_revision_acceptance_commits_only_explicit_files(tmp_path, repositories):
    repo, remote = repositories
    rt, _ = make_runtime(tmp_path, persistence_path=tmp_path / 'state.sqlite3')
    try:
        base = git(repo, 'rev-parse', 'HEAD')
        (repo / 'selected.txt').write_bytes(b'reviewed\n')
        (repo / '-new [file].txt').write_bytes(b'new\n')
        (repo / 'deleted.txt').unlink()
        (repo / 'other.txt').write_bytes(b'unrelated staged work\n')
        git(repo, 'add', 'other.txt')
        before = (repo / '.git' / 'index').read_bytes()
        answer = propose_git_commit(rt.state, repo.name, ['selected.txt', '-new [file].txt', 'deleted.txt'],
                                    'Commit the reviewed files\n\nMore details')
        assert 'Pending Git commit' in answer, answer
        [entry] = public_frame(rt, 'server')['pending']
        assert entry['kind'] == 'git_commit'
        assert 'Remote push: NO (local commit only)' in entry['diff']
        assert '+reviewed' in entry['diff'] and 'unrelated staged work' not in entry['diff']
        assert 'More details' in entry['diff']
        assert (repo / '.git' / 'index').read_bytes() == before
        assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base
        with pytest.raises(ValueError, match='review it again'):
            rt.decide_file_pending(entry['id'], accept=True, revision='stale')
        assert 'accepted' in rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
        assert not rt.pending()
        with pytest.raises(ValueError, match='no longer pending'):
            rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    finally:
        rt.close()
    result = rt.state.edit_store.all()[entry['id']]
    assert result.status == 'applied', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'main') == base
    assert git(repo, 'diff', '--cached', '--name-only') == 'other.txt'
    assert git(repo, 'show', 'HEAD:selected.txt') == 'reviewed'
    assert git(repo, 'show', 'HEAD:other.txt') == 'base'
    assert git(repo, 'ls-tree', '--name-only', 'HEAD').splitlines() == ['-new [file].txt', 'other.txt', 'selected.txt']


def test_reject_does_not_commit_push_or_discard_other_staged_files(tmp_path, repositories):
    repo, remote = repositories
    rt, _ = make_runtime(tmp_path)
    try:
        base = git(repo, 'rev-parse', 'HEAD')
        (repo / 'selected.txt').write_bytes(b'reviewed\n')
        assert 'Pending Git' in propose_git_commit(rt.state, str(repo), ['selected.txt'], 'Rejected fixture')
        [entry] = public_frame(rt, 'server')['pending']
        rt.decide_file_pending(entry['id'], accept=False, revision=entry['revision'])
        assert not rt.pending()
        assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base
        assert git(repo, 'diff', '--cached', '--name-only') == ''
    finally:
        rt.close()


def test_changed_file_is_not_approved_but_remote_config_is_irrelevant(repositories):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    changed = repo / 'selected.txt'
    changed.write_bytes(b'proposed\n')
    root, plan, _ = prepare_commit(repo, [changed.name], 'Stale fixture')
    changed.write_bytes(b'changed after review\n')
    status, detail = apply_commit(root, plan)
    assert status == 'rejected' and 'changed after review' in detail
    assert not (repo / '.git' / 'index.lock').exists()
    git(repo, 'remote', 'set-url', '--push', 'origin', (repo.parent / 'other.git').as_posix())
    changed.write_bytes(b'proposed\n')
    assert apply_commit(root, plan)[0] == 'applied'
    assert git(repo, 'rev-parse', 'HEAD^') == git(remote, 'rev-parse', 'main') == base


def test_partial_staging_and_wildcard_selection_are_refused(repositories):
    repo, _ = repositories
    file = repo / 'selected.txt'
    file.write_bytes(b'staged\n')
    git(repo, 'add', file.name)
    file.write_bytes(b'working\n')
    root, plan, _ = prepare_commit(repo, [file.name], 'Partial staging fixture')
    status, detail = apply_commit(root, plan)
    assert status == 'rejected' and 'partial staging' in detail
    assert git(repo, 'show', ':selected.txt') == 'staged'
    with pytest.raises(GitError):
        prepare_commit(repo, ['*.txt'], 'Not a glob')


def truncated_excerpt(preview):
    _, label, diff = preview.partition('\nReviewed diff:\n')
    assert label
    excerpt, marker, notice = diff.partition('\n*** Diff preview truncated for display')
    assert marker
    assert len(excerpt.encode('utf-8')) <= MAX_REVIEW_BYTES
    assert excerpt.endswith('\n')
    return excerpt, notice


def test_large_mixed_pending_commit_lists_every_file_and_commits_only_selection(tmp_path, repositories):
    repo, remote = repositories
    suffix = ' long path' * 7 + '.txt'
    deleted = [f'a-delete-{i:03}{suffix}' for i in range(80)]
    modified = [f'm-modify-{i:03}{suffix}' for i in range(30)]
    added = [f'z-add-{i:03}{suffix}' for i in range(30)]
    for name in deleted:
        (repo / name).write_bytes(b'deleted body must not be in the excerpt\n' * 1000)
    for name in modified:
        (repo / name).write_bytes(b'before cleanup\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'Seed cleanup files')
    git(repo, 'push')
    base = git(repo, 'rev-parse', 'HEAD')
    for name in deleted:
        (repo / name).unlink()
    for name in modified:
        (repo / name).write_bytes(b'after cleanup\n')
    for name in added:
        (repo / name).write_bytes(b'new cleanup file\n')
    (repo / 'other.txt').write_bytes(b'unrelated staged work\n')
    git(repo, 'add', 'other.txt')
    before = (repo / '.git' / 'index').read_bytes()

    rt, _ = make_runtime(tmp_path, persistence_path=tmp_path / 'state.sqlite3')
    try:
        answer = propose_git_commit(rt.state, str(repo), deleted + modified + added, 'Large mixed cleanup')
        assert 'Pending Git' in answer, answer
        [entry] = public_frame(rt, 'server')['pending']
        preview = entry['diff']
        summary = preview.partition('\nDiffstat:\n')[0].splitlines()
        assert 'Files (140 files: 30 modified, 30 added, 80 deleted):' in summary
        for status, names in [('D', deleted), ('M', modified), ('A', added)]:
            assert all(f'  {status} {name}' in summary for name in names)
        assert '\nDiffstat:\n' in preview
        assert '140 files changed, 60 insertions(+), 80030 deletions(-)' in preview
        excerpt, notice = truncated_excerpt(preview)
        assert '+after cleanup' in excerpt and '+new cleanup file' in excerpt
        assert 'deleted body must not be in the excerpt' not in excerpt
        assert '140 files: 30 modified, 30 added, 80 deleted' in notice
        assert 'Full removal diffs for 80 deleted files omitted' in notice
        tree = next(line.split()[-1] for line in summary if line.startswith('Reviewed tree: '))
        assert f'exact reviewed Git tree OID: {tree}' in notice
        assert (repo / '.git' / 'index').read_bytes() == before
        assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base
        rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
        assert not rt.pending()
    finally:
        rt.close()

    assert rt.state.edit_store.all()[entry['id']].status == 'applied', rt.snapshot().messages
    assert git(remote, 'rev-parse', 'main') == base
    assert git(repo, 'rev-parse', 'HEAD^{tree}') == tree
    assert git(repo, 'rev-parse', 'HEAD^') == base
    assert git(repo, 'diff', '--cached', '--name-only') == 'other.txt'
    assert git(repo, 'show', ':other.txt') == 'unrelated staged work'
    assert git(repo, 'show', 'HEAD:other.txt') == 'base'


@pytest.mark.parametrize('tamper', [False, True])
def test_large_single_file_pending_commit_is_bounded_and_bound_to_tree(tmp_path, repositories, tamper):
    repo, remote = repositories
    changed = repo / 'selected.txt'
    changed.write_bytes(b'reviewed\x1b\n' + ('é' * 103 + '\n').encode() * 12_000)
    blob = git(repo, 'hash-object', changed.name)
    base = git(repo, 'rev-parse', 'HEAD')
    rt, _ = make_runtime(tmp_path)
    try:
        answer = propose_git_commit(rt.state, str(repo), [changed.name], 'Large single-file diff')
        assert 'Pending Git' in answer, answer
        [entry] = public_frame(rt, 'server')['pending']
        preview = entry['diff']
        assert '\n  M selected.txt\n' in preview
        assert '1 file changed' in preview
        excerpt, notice = truncated_excerpt(preview)
        assert '+reviewed<U+001B>' in excerpt
        assert excerpt.splitlines()[-1] == '+' + 'é' * 103
        assert '1 file: 1 modified, 0 added, 0 deleted' in notice
        tree = next(line.split()[-1] for line in preview.splitlines() if line.startswith('Reviewed tree: '))
        assert f'exact reviewed Git tree OID: {tree}' in notice
        if tamper:
            # Change bytes outside the excerpt; approval still checks the entire tree.
            with changed.open('ab') as stream:
                stream.write(b'not reviewed\n')
        rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
        assert not rt.pending()
    finally:
        rt.close()

    status = rt.state.edit_store.all()[entry['id']].status
    if tamper:
        assert status == 'rejected', rt.snapshot().messages
        assert any('changed after review' in message for _, message in rt.snapshot().messages)
        assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base
        assert not (repo / '.git' / 'index.lock').exists()
    else:
        assert status == 'applied', rt.snapshot().messages
        assert git(remote, 'rev-parse', 'main') == base
        assert git(repo, 'rev-parse', 'HEAD^{tree}') == tree
        assert git(repo, 'rev-parse', 'HEAD:selected.txt') == blob


@pytest.mark.parametrize('mixed', [False, True])
def test_oversized_removal_with_few_lines_is_bounded(repositories, mixed):
    repo, _ = repositories
    removed = repo / 'deleted.txt'
    removed.write_bytes(b'removed line\n' + b'x' * (MAX_REVIEW_BYTES * 2) + b'\n')
    git(repo, 'add', removed.name)
    git(repo, 'commit', '-m', 'Seed long lines')
    git(repo, 'push')
    removed.unlink()
    files = [removed.name]
    if mixed:
        (repo / 'selected.txt').write_bytes(b'visible change\n')
        files.append('selected.txt')

    _, _, preview = prepare_commit(repo, files, 'Delete long lines')
    excerpt, notice = truncated_excerpt(preview)
    assert '\n  D deleted.txt\n' in preview
    if mixed:
        assert '+visible change' in excerpt
        assert '-removed line' not in excerpt
        assert 'Full removal diffs for 1 deleted file omitted' in notice
    else:
        assert excerpt.endswith('-removed line\n')
        assert 'omitted' not in notice


def test_small_patch_including_deletion_is_preserved(repositories):
    repo, _ = repositories
    (repo / 'deleted.txt').unlink()
    (repo / 'selected.txt').write_bytes(b'small change\n')
    root, plan, preview = prepare_commit(repo, ['deleted.txt', 'selected.txt'], 'Small mixed change')
    assert apply_commit(root, plan)[0] == 'applied'
    patch = git(repo, 'diff', '--no-ext-diff', '--no-textconv', '--no-color', '--no-renames',
                '--full-index', '--patch', plan.base, plan.tree, '--')
    assert preview.split('\nReviewed diff:\n', 1)[1] == patch + '\n'


def test_file_limit_is_enforced(repositories):
    repo, _ = repositories
    files = [f'selected-{i}.txt' for i in range(MAX_FILES + 1)]
    with pytest.raises(GitError, match='List 1–2000 explicit repository-relative files'):
        prepare_commit(repo, files, 'Too many files')


def test_path_chunks_count_quoted_utf16_units_and_items():
    name = 'a " path ' + '😀' * 100
    files = [f'{name}{i:03}.txt' for i in range(140)]
    chunks = list(_chunk_paths(files))
    assert [file for chunk in chunks for file in chunk] == files
    assert len(chunks) >= 3  # The byte/character budget splits before the item limit.
    for chunk in chunks:
        assert len(chunk) <= 100
        assert len(subprocess.list2cmdline(chunk).encode('utf-16-le')) // 2 < 12_000
    assert [len(chunk) for chunk in _chunk_paths([f'{i}.txt' for i in range(140)])] == [100, 40]


def test_filter_and_partial_staging_checks_cover_later_path_chunks(repositories):
    repo, remote = repositories
    files = [f'new-{i}.txt' for i in range(101)]
    for name in files:
        (repo / name).write_bytes(b'new\n')
    (repo / '.gitattributes').write_bytes(b'selected.txt filter=lfs\n')
    selected = repo / 'selected.txt'
    selected.write_bytes(b'staged\n')
    with pytest.raises(GitError, match='custom Git clean filters'):
        prepare_commit(repo, files + [selected.name], 'Unsupported filter in the second chunk')
    (repo / '.gitattributes').unlink()
    git(repo, 'add', selected.name)
    selected.write_bytes(b'working\n')
    base = git(repo, 'rev-parse', 'HEAD')
    root, plan, _ = prepare_commit(repo, files + [selected.name], 'Partially staged in the second chunk')
    status, detail = apply_commit(root, plan)
    assert status == 'rejected' and 'partial staging' in detail
    assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base
    assert git(repo, 'show', ':selected.txt') == 'staged'


def test_multiple_disjoint_commits_proposed_in_one_turn_apply_sequentially(tmp_path, repositories):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    (repo / 'selected.txt').write_bytes(b'commit one\n')
    (repo / 'added_one.txt').write_bytes(b'new one\n')
    (repo / 'other.txt').write_bytes(b'commit two\n')
    (repo / 'deleted.txt').unlink()
    (repo / 'staged_elsewhere.txt').write_bytes(b'unrelated staged\n')
    git(repo, 'add', 'staged_elsewhere.txt')

    rt, _ = make_runtime(tmp_path, persistence_path=tmp_path / 'state.sqlite3')
    try:
        assert 'Pending Git' in propose_git_commit(
            rt.state, str(repo), ['selected.txt', 'added_one.txt'], 'Commit 1 of 2'
        )
        assert 'Pending Git' in propose_git_commit(
            rt.state, str(repo), ['other.txt', 'deleted.txt'], 'Commit 2 of 2'
        )
        pending = public_frame(rt, 'server')['pending']
        assert len(pending) == 2
        # Approve Commit 2 first, then Commit 1 (order-independent for disjoint files).
        rt.decide_file_pending(pending[1]['id'], accept=True, revision=pending[1]['revision'])
        assert rt._git_worker is not None
        rt._git_worker.join(timeout=15)
        first_commit = git(repo, 'rev-parse', 'HEAD')
        assert first_commit != base
        assert git(remote, 'rev-parse', 'main') == base
        assert git(repo, 'rev-parse', 'HEAD^') == base
        rt.decide_file_pending(pending[0]['id'], accept=True, revision=pending[0]['revision'])
        assert rt._git_worker is not None
        rt._git_worker.join(timeout=15)
        assert not rt.pending()
    finally:
        rt.close()

    assert git(remote, 'rev-parse', 'main') == base
    assert git(repo, 'rev-parse', 'HEAD^') == first_commit
    assert git(repo, 'show', 'HEAD:selected.txt') == 'commit one'
    assert git(repo, 'show', 'HEAD:added_one.txt') == 'new one'
    assert git(repo, 'show', 'HEAD:other.txt') == 'commit two'
    assert 'deleted.txt' not in git(repo, 'ls-tree', '--name-only', 'HEAD').splitlines()
    assert git(repo, 'diff', '--cached', '--name-only') == 'staged_elsewhere.txt'


def test_batched_commits_reject_overlapping_files_tampering_or_non_ff_head(repositories):
    repo, remote = repositories
    (repo / 'selected.txt').write_bytes(b'overlap change\n')
    (repo / 'other.txt').write_bytes(b'other change\n')
    root, plan1, _ = prepare_commit(repo, ['selected.txt'], 'First commit')
    _, plan_overlap, _ = prepare_commit(repo, ['selected.txt', 'other.txt'], 'Overlapping commit')
    _, plan_tampered, _ = prepare_commit(repo, ['other.txt'], 'Tampered commit')

    assert apply_commit(root, plan1)[0] == 'applied'

    # Overlapping file changed on HEAD -> must reject.
    status, detail = apply_commit(root, plan_overlap)
    assert status == 'rejected' and 'changed on HEAD after review' in detail

    # Disjoint file tampered in working tree after review -> must reject.
    (repo / 'other.txt').write_bytes(b'tampered after review\n')
    status, detail = apply_commit(root, plan_tampered)
    assert status == 'rejected' and 'changed after review' in detail

    # Restore reviewed bytes, but rewrite the reviewed base itself (non-fast-forward ancestry) -> must reject.
    git(repo, 'reset', '--soft', plan_tampered.base)
    git(repo, 'commit', '--amend', '--no-edit', '-m', 'Rewritten base')
    (repo / 'other.txt').write_bytes(b'other change\n')
    rewritten = git(repo, 'rev-parse', 'HEAD')
    status, detail = apply_commit(root, plan_tampered)
    assert status == 'rejected' and 'HEAD changed after review' in detail
    assert git(repo, 'rev-parse', 'HEAD') == rewritten
    assert git(remote, 'rev-parse', 'main') == plan_tampered.base


@pytest.mark.parametrize('mode', ['no_remote', 'no_upstream', 'linked'])
def test_f9_local_commit_without_upstream(tmp_path, repositories, mode):
    repo, bare = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    if mode == 'linked':
        worktree = tmp_path / 'linked checkout'
        git(repo, 'worktree', 'add', '-b', 'feature/offline', str(worktree))
    else:
        worktree = repo
        git(repo, 'switch', '--no-track', '-c', 'feature/offline')
        if mode == 'no_remote':
            git(repo, 'remote', 'remove', 'origin')
    assert git(worktree, 'for-each-ref', '--format=%(upstream)', 'refs/heads/feature/offline') == ''
    (worktree / 'selected.txt').write_bytes(b'offline change\n')
    subdir = worktree / 'subdir'
    subdir.mkdir()
    rt, _ = make_runtime(tmp_path)
    with closing(rt):
        answer = propose_git_commit(rt.state, str(subdir), ['selected.txt'], 'Offline commit')
        assert 'Pending Git commit' in answer, answer
        [entry] = public_frame(rt, 'server')['pending']
        assert entry['path'] == str(worktree)
        assert 'Remote push: NO (local commit only)' in entry['diff']
        rt.decide_file_pending(entry['id'], accept=True, revision=entry['revision'])
    assert rt.state.edit_store.get(entry['id']).status == 'applied', rt.snapshot().messages
    assert git(worktree, 'show', 'HEAD:selected.txt') == 'offline change'
    assert git(worktree, 'rev-parse', 'HEAD^') == git(bare, 'rev-parse', 'main') == base
    assert git(repo, 'rev-parse', 'main') == base


@pytest.mark.parametrize(('status', 'recovered_status'), [('pending', 'rejected'), ('applying', 'outcome_unknown')])
def test_legacy_commit_and_push_review_cannot_be_reapproved(tmp_path, repositories, status, recovered_status):
    repo, remote = repositories
    base = git(repo, 'rev-parse', 'HEAD')
    db = tmp_path / 'runtime.sqlite3'
    (repo / 'selected.txt').write_text('reviewed change\n', encoding='utf-8')
    rt, _ = make_runtime(tmp_path, persistence_path=db)
    with closing(rt):
        assert 'Pending Git commit' in propose_git_commit(rt.state, repo.name, ['selected.txt'], 'Reviewed change')
        [identity] = rt.pending()
        with rt._store.transaction() as connection:
            [raw] = connection.execute('SELECT payload FROM proposals WHERE id=?', (identity,)).fetchone()
            legacy = json.loads(raw)
            legacy['status'] = status
            legacy['diff'] = 'COMMIT AND PUSH'
            legacy['git_commit'].update(remote='origin', remote_ref='refs/heads/main', url_sha256='0' * 64)
            connection.execute('UPDATE proposals SET payload=? WHERE id=?', (json.dumps(legacy), identity))
    restored, _ = make_runtime(tmp_path, persistence_path=db)
    with closing(restored):
        assert not restored.pending()
        assert restored.state.edit_store.get(identity).status == recovered_status
        with pytest.raises(ValueError, match='no longer pending'):
            restored.decide_pending(identity, accept=True)
    assert git(repo, 'rev-parse', 'HEAD') == git(remote, 'rev-parse', 'main') == base


def test_detached_head_rejected_at_proposal_and_approval(repositories):
    repo, _ = repositories
    (repo / 'selected.txt').write_bytes(b'reviewed\n')
    root, plan, _ = prepare_commit(repo, ['selected.txt'], 'Proposed commit')
    git(repo, 'switch', '--detach')
    with pytest.raises(GitError, match='not detached HEAD'):
        prepare_commit(repo, ['selected.txt'], 'Detached commit')
    status, detail = apply_commit(root, plan)
    assert status == 'rejected' and 'not detached HEAD' in detail
    assert git(repo, 'rev-parse', 'HEAD') == plan.base
