"""Gate B mode, selection, and sealed snapshot tests with real Git checkouts."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from night_shifts.gate_b_iso import build_frozen_input_iso
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import PreviewError, parse_profile
from night_shifts.gate_b_stage import load_sealed_workspace, stage_preview
from tests._git_fixtures import git_commit_fast, init_repo, template_git

pytestmark = [
    pytest.mark.skipif(shutil.which('git') is None, reason='Git required'),
    pytest.mark.slow,
    pytest.mark.integration,
]


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
         '-c', 'commit.gpgSign=false', *args],
        check=True, capture_output=True, timeout=20,
        env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull},
    ).stdout


def put(repo: Path, name: str, data: bytes) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def profile(repo: Path, **options):
    return parse_profile(canonical({'version': 1, 'sources': [
        {'name': 'code', 'kind': 'git', 'path': str(repo), 'access': 'writable', **options},
    ]}))


def files(preview):
    return {item['path']: item['sha256'] for item in preview['manifest']['sources'][0]['entries'] if item['kind'] == 'file'}


def _build_checkout(root, linked):
    repo = root / 'repo'
    published = init_repo(repo, {
        'current.txt': b'published\n',
        'staged.txt': b'old stage\n',
        'delete.txt': b'bye\n',
        '.gitignore': b'ignored.txt\n',
        'ignored.txt': b'tracked despite ignore\n',
    }, force_add=True, message='published')
    template_git(repo, 'update-ref', 'refs/remotes/origin/main', published)
    if linked:
        template_git(repo, 'switch', '-c', 'feature')
    put(repo, 'current.txt', b'committed\n')
    template_git(repo, 'add', 'current.txt')
    git_commit_fast(repo, 'local only')
    committed = template_git(repo, 'rev-parse', 'HEAD').decode().strip()
    if linked:
        template_git(repo, 'switch', 'main')
    return published, committed


@pytest.fixture(params=[False, True], ids=['repository', 'linked-worktree'])
def checkout(tmp_path, request, git_templates):
    repo = tmp_path / 'repo'
    published, committed = git_templates.copy(_build_checkout, request.param, repo=repo)
    if request.param:
        linked = tmp_path / 'linked'
        git(repo, 'worktree', 'add', str(linked), 'feature')
        return linked, published, committed, 'feature'
    return repo, published, committed, 'main'


def test_modes_select_the_right_bytes_and_pin_provenance(checkout, tmp_path):
    repo, published, committed, branch = checkout
    put(repo, 'current.txt', b'staged version\n')
    put(repo, 'staged.txt', b'staged edit\n')
    put(repo, 'staged-add.txt', b'staged addition\n')
    git(repo, 'add', 'current.txt', 'staged.txt', 'staged-add.txt')
    put(repo, 'current.txt', b'latest working bytes\r\n')
    put(repo, 'new.txt', b'untracked\n')
    put(repo, 'nested/ignored.txt', b'do not include\n')
    (repo / 'delete.txt').unlink()
    upstream = 'refs/remotes/origin/main'
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()
    with pytest.raises(PreviewError, match='not proven reachable'):
        build_preview(profile(repo, input_mode='published', upstream=upstream))
    for mode, options, oid, expected in (
        ('published', {'upstream': upstream, 'revision': published}, published, b'published\n'),
        ('committed', {'revision': committed}, committed, b'committed\n'),
        ('working_tree', {}, committed, b'latest working bytes\r\n'),
    ):
        spec = profile(repo, input_mode=mode, **options)
        preview = build_preview(spec)
        info = preview['sources'][0]
        assert (info['input_mode'], info['branch'], info['base_commit']) == (mode, branch, oid)
        payload = files(preview)
        assert payload['current.txt'] == digest(expected)
        assert payload['ignored.txt'] == digest(b'tracked despite ignore\n')
        assert 'nested/ignored.txt' not in payload
        if mode == 'working_tree':
            assert payload['staged.txt'] == digest(b'staged edit\n')
            assert payload['new.txt'] == digest(b'untracked\n')
            assert payload['staged-add.txt'] == digest(b'staged addition\n')
            assert 'delete.txt' not in payload
            assert info['dirty_counts'] == {'modified': 2, 'added': 2, 'deleted': 1}
        else:
            assert {'new.txt', 'staged-add.txt'}.isdisjoint(payload)
            assert 'delete.txt' in payload
        destination = tmp_path / mode
        stage_preview(spec, preview, preview['preview_sha256'], destination)
        assert (destination / 'workspace/code/current.txt').read_bytes() == expected
    with pytest.raises(PreviewError, match='requires revision HEAD'):
        profile(repo, input_mode='working_tree', revision=published)
    with pytest.raises(PreviewError):
        profile(repo, input_mode='published', upstream=upstream, allow_unpublished=True)
    with pytest.raises(PreviewError):
        profile(repo, input_mode='committed', upstream=upstream)
    git(repo, 'checkout', '--detach', committed)
    assert build_preview(profile(repo, input_mode='committed'))['sources'][0]['branch'] is None


def _build_eol_checkout(root, mode):
    repo = root / 'repo'
    rules = b'*.raw -text\n'
    if mode == 'attributes':
        rules += b'*.txt text=auto eol=crlf\n*.bin text=auto eol=crlf\n'
    init_repo(repo, {
        '.gitattributes': rules,
        'sample.txt': b'first\nsecond\n',
        'sample.bin': b'\0first\nsecond\n',
        'sample.raw': b'first\nsecond\n',
    }, message='EOL fixtures')
    if mode != 'attributes':
        template_git(repo, 'config', 'core.autocrlf', 'true')
    if mode != 'linked-autocrlf':
        (repo / 'sample.txt').unlink()
        template_git(repo, 'checkout', '--', 'sample.txt')


@pytest.fixture(params=['autocrlf', 'attributes', 'linked-autocrlf'])
def eol_checkout(tmp_path, request, monkeypatch, git_templates):
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    repo = tmp_path / 'eol-repo'
    git_templates.copy(_build_eol_checkout, request.param, repo=repo)
    if request.param == 'linked-autocrlf':
        git(repo, 'worktree', 'add', '-b', 'linked', str(tmp_path / 'eol-linked'))
        repo = tmp_path / 'eol-linked'
    assert git(repo, 'status', '--porcelain') == b''
    assert (repo / 'sample.txt').read_bytes() == b'first\r\nsecond\r\n'
    return repo


def test_clean_eol_checkout_preserves_exact_sealed_bytes(eol_checkout, tmp_path):
    spec = profile(eol_checkout, input_mode='working_tree')
    raw = b'first\r\nsecond\r\n'
    preview = build_preview(spec)
    assert preview['sources'][0]['dirty_counts'] == {'modified': 0, 'added': 0, 'deleted': 0}
    assert files(preview)['sample.txt'] == hashlib.sha256(raw).hexdigest()
    dst = tmp_path / 'eol-snapshot'
    seal = stage_preview(spec, preview, preview['preview_sha256'], dst)
    load_sealed_workspace(dst, spec, preview['preview_sha256'], seal['manifest_sha256']).verify_payload()
    assert (dst / 'workspace/code/sample.txt').read_bytes() == raw


def test_content_edit_in_crlf_file_counts_as_modified(eol_checkout):
    put(eol_checkout, 'sample.txt', b'first\r\nchanged\r\n')
    assert git(eol_checkout, 'status', '--porcelain') == b' M sample.txt\n'
    preview = build_preview(profile(eol_checkout, input_mode='working_tree'))
    assert preview['sources'][0]['dirty_counts']['modified'] == 1


@pytest.mark.parametrize(('path', 'data'), [
    ('sample.bin', b'\0first\r\nsecond\r\n'),
    ('sample.raw', b'first\r\nsecond\r\n'),
    ('sample.txt', b'first\rsecond\r\n'),
])
def test_eol_changes_that_git_considers_modified(eol_checkout, path, data):
    put(eol_checkout, path, data)
    assert git(eol_checkout, 'status', '--porcelain') == f' M {path}\n'.encode('ascii')
    preview = build_preview(profile(eol_checkout, input_mode='working_tree'))
    assert preview['sources'][0]['dirty_counts']['modified'] == 1


def test_autocrlf_preserves_legacy_crlf_in_index(checkout):
    repo, _, _, _ = checkout
    put(repo, 'current.txt', b'committed\r\n')
    git(repo, 'add', 'current.txt')  # Stage CRLF with autocrlf still disabled.
    git(repo, 'config', 'core.autocrlf', 'true')
    assert git(repo, 'status', '--porcelain') == b'M  current.txt\n'
    preview = build_preview(profile(repo, input_mode='working_tree'))
    assert preview['sources'][0]['dirty_counts']['modified'] == 1


def test_eol_comparison_never_uses_external_filters(eol_checkout):
    put(eol_checkout, '.gitattributes', b'*.txt text eol=crlf filter=forbidden\n')
    git(eol_checkout, 'config', 'filter.forbidden.required', 'true')
    for driver in ('clean', 'smudge', 'process'):
        git(eol_checkout, 'config', f'filter.forbidden.{driver}', 'nonexistent-gate-b-filter')
    spec = profile(eol_checkout, input_mode='working_tree', include=['sample.txt'])
    assert build_preview(spec)['sources'][0]['dirty_counts']['modified'] == 0


def test_working_tree_rules_are_ordered_and_never_override_git_ignore(checkout, tmp_path, monkeypatch):
    repo, _, _, _ = checkout
    global_ignore = tmp_path / 'global-ignore'
    global_ignore.write_bytes(b'global-ignore.txt\n')
    global_config = tmp_path / 'gitconfig'
    git(repo, 'config', '--file', str(global_config), 'core.excludesFile', global_ignore.as_posix())
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(global_config))
    private = ['.venv/payload', 'venv/payload', '.agent_chat_history/chat', '.agent_memory/private',
               '.agent_state/state', 'logs/debug', 'cache/local.db', 'a.sqlite', 'a.sqlite3', 'a.sqlite-wal',
               'a.sqlite-shm', 'nested/__pycache__/foo.pyc', '.pytest_cache/node', '.ruff_cache/file',
               '.mypy_cache/file', 'nested/.env.secret', 'nested/providers.toml', 'token.key', 'token.pem',
               'global-ignore.txt', 'other/ignored.txt', 'drop.txt']
    for name in private:
        put(repo, name, b'not for export\n')
    # The extra defaults protect tracked files too; they are not Git ignore rules.
    git(repo, 'add', '-f', 'logs/debug', 'cache/local.db')
    git(repo, 'commit', '-m', 'tracked runtime fixtures')
    assert {'logs/debug', 'cache/local.db'} <= files(build_preview(profile(repo, input_mode='committed'))).keys()
    put(repo, '.sandboxignore', b'drop.txt\n!token.key\n')
    put(repo, 'logs/keep', b'allowed\n')
    spec = profile(repo, input_mode='working_tree', exclude=['token.key', '!logs/keep', '!nested/.env.secret',
                                                            '!other/ignored.txt', '!global-ignore.txt'])
    preview = build_preview(spec)
    assert set(files(preview)).intersection(private) == {'nested/.env.secret'}
    assert 'logs/keep' in files(preview)
    assert preview['sources'][0]['sensitive_name_warnings'] == ['nested/.env.secret']
    opted_out = build_preview(profile(repo, input_mode='working_tree', include_default_excludes=False))
    assert set(files(opted_out)).intersection(private) == set(private) - {'global-ignore.txt', 'other/ignored.txt', 'drop.txt'}


def test_selected_links_rejected_and_frozen_payload_verified(checkout, tmp_path):
    repo, _, _, _ = checkout
    outside = tmp_path / 'outside'
    put(outside, 'current.txt', b'outside')
    link = repo / 'link.txt'
    try:
        link.symlink_to(outside / 'current.txt')
    except OSError:
        pytest.skip('symlinks unavailable')
    with pytest.raises(PreviewError, match='link or reparse point'):
        build_preview(profile(repo, input_mode='working_tree'))
    link.unlink()
    (repo / 'dir').symlink_to(outside, target_is_directory=True)
    with pytest.raises(PreviewError):
        build_preview(profile(repo, input_mode='working_tree'))
    spec = profile(repo, input_mode='working_tree', exclude=['dir'])
    preview = build_preview(spec)
    dst = tmp_path / 'snapshot'
    seal = stage_preview(spec, preview, preview['preview_sha256'], dst)
    snapshot = load_sealed_workspace(dst, spec, preview['preview_sha256'], seal['manifest_sha256'])
    (dst / 'workspace/code/current.txt').write_bytes(b'tampered!\n')
    with pytest.raises(PreviewError, match='destination readback differs'):
        build_frozen_input_iso(snapshot, tmp_path / 'out.iso')
    assert not os.path.lexists(tmp_path / 'out.iso')
