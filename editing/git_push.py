"""Review and explicitly publish an exact local Git commit."""
from __future__ import annotations

import hashlib
from pathlib import Path

from editing.git_commit import (
    _DIFF_OPTIONS,
    MAX_REVIEW_BYTES,
    GitError,
    _branch,
    _check_git_destinations,
    _check_local_push,
    _git,
    _render_patch,
    _repo_dirs,
    _visible,
)
from editing.model import EditStatus, GitPushPlan
from runtime.runtime_guard import require_runtime_write

_HEADS = 'refs/heads/'
_COMMIT_LIMIT = 50


def _push_repo(location: Path, installation_root: Path | None) -> Path:
    # A push can also update local remote-tracking refs.
    require_runtime_write(location, installation_root)
    repo, git_dir, common_dir = _repo_dirs(location)
    _check_git_destinations(installation_root, repo, git_dir, common_dir)
    return repo


def _push_url(repo: Path, remote: str, ref: str, installation_root: Path | None) -> str:
    if not isinstance(remote, str) or not remote or not remote.isprintable() or remote.startswith('-'):
        raise GitError('Specify a configured Git remote name, not a URL')
    try:
        _git(repo, 'check-ref-format', f'refs/remotes/{remote}/target')
    except GitError:
        raise GitError('Invalid Git remote name') from None
    if not ref.startswith(_HEADS) or not ref.isprintable() or ref[len(_HEADS):].startswith('-'):
        raise GitError('Specify a valid remote branch name (short or refs/heads/...)')
    try:
        _git(repo, 'check-ref-format', ref)
    except GitError:
        raise GitError('Invalid remote branch name') from None
    try:
        url = _git(repo, 'remote', 'get-url', '--push', '--all', '--', remote).decode().removesuffix('\n')
    except (GitError, UnicodeError):
        raise GitError('Could not resolve the configured Git remote push URL') from None
    if not url or not url.isprintable():
        raise GitError('The remote must have exactly one printable push URL')
    _check_local_push(repo, url, installation_root)
    return url


def _upstream_setting(repo: Path, branch: str, setting: str) -> str:
    # Git uses the first merge ref as the upstream when several are configured.
    lookup = '--get-all' if setting == 'merge' else '--get'
    try:
        values = _git(repo, 'config', '--null', lookup, f'branch.{branch[len(_HEADS):]}.{setting}')
    except GitError:
        return ''
    return values.split(b'\0', 1)[0].decode()


def _push_summary(repo: Path, plan: GitPushPlan) -> str:
    # Prefer Git's configured fetch mapping for the upstream; for other target
    # branches, use the conventional remote-tracking ref if present locally.
    raw = _git(repo, 'for-each-ref', '--format=%(upstream:remotename)%00%(upstream:remoteref)%00%(upstream)',
               plan.branch).decode().rstrip('\r\n')
    remote, ref, tracking = raw.split('\0')
    if (remote, ref) != (plan.remote, plan.remote_ref) or not tracking:
        tracking = f'refs/remotes/{plan.remote}/{plan.remote_ref[len(_HEADS):]}'
    try:
        base = _git(repo, 'rev-parse', '--verify', f'{tracking}^{{commit}}').decode().strip()
    except GitError:
        return 'No local tracking ref for the target; unpushed commits and diffstat are unavailable.'
    commits = _git(repo, 'log', '--no-notes', '--no-show-signature', '--format=%H %s', f'-{_COMMIT_LIMIT + 1}',
                   f'{base}..{plan.commit}', '--', max_output=MAX_REVIEW_BYTES)
    excerpt, clipped = _render_patch(commits)
    subjects = excerpt.rstrip('\n').split('\n') if excerpt else []
    listing = '\n'.join(subjects[:_COMMIT_LIMIT]) or ('(none shown)' if clipped else '(none)')
    if clipped or len(subjects) > _COMMIT_LIMIT:
        listing += '\n(Commit listing truncated.)'
    stat = _git(repo, 'diff', *_DIFF_OPTIONS, '--stat=100,80,50', base, plan.commit, '--')
    return (f'Local tracking ref: {tracking} ({base}; may be out of date)\n'
            f'Unpushed commits (relative to local tracking ref):\n{listing}\n\n'
            f'Diffstat (target snapshot to pinned commit):\n{stat.decode("utf-8", errors="backslashreplace") or "(no changes)"}')


def prepare_push(location: Path, remote: str | None = None, branch: str | None = None, *,
                 installation_root: Path | None = None) -> tuple[Path, GitPushPlan, str]:
    repo = _push_repo(location, installation_root)
    local_branch, commit = _branch(repo)
    if remote is None:
        remote = _upstream_setting(repo, local_branch, 'remote')
        if remote in ('', '.'):
            raise GitError('No configured upstream remote; specify remote explicitly')
    if branch is None:
        ref = _upstream_setting(repo, local_branch, 'merge')
        if not ref:
            raise GitError('No configured upstream branch; specify branch explicitly')
    else:
        if not isinstance(branch, str) or not branch:
            raise GitError('Specify a valid remote branch name (short or refs/heads/...)')
        ref = branch if branch.startswith('refs/') else _HEADS + branch
    url = _push_url(repo, remote, ref, installation_root)
    plan = GitPushPlan(local_branch, commit, remote, ref, hashlib.sha256(url.encode()).hexdigest())
    preview = (f'REMOTE GIT PUSH — approval will push to the remote using the backend account’s Git credentials.\n'
               f'Repository: {repo}\nLocal branch: {local_branch}\nPinned commit: {commit}\n'
               f'Push to: {remote} → {ref}\nForce push: NO\n\n{_push_summary(repo, plan)}')
    return repo, plan, _visible(preview)


def apply_push(repo: Path, plan: GitPushPlan, *,
               installation_root: Path | None = None) -> tuple[EditStatus, str]:
    try:
        if _push_repo(repo, installation_root) != repo:
            raise GitError('Repository changed after review')
        if _branch(repo) != (plan.branch, plan.commit):
            raise GitError('Branch or HEAD changed after review; propose again')
        url = _push_url(repo, plan.remote, plan.remote_ref, installation_root)
        if hashlib.sha256(url.encode()).hexdigest() != plan.url_sha256:
            raise GitError('Push destination changed after review; propose again')
    except (OSError, ValueError) as exc:
        return 'rejected', f'No push: {exc}.'

    try:
        # Peel the OID to avoid matching a branch named after the hash.
        # Disable implicit tags, submodules, mirroring, and force updates.
        _git(repo, 'push', '--porcelain', '--no-force', '--no-follow-tags', '--recurse-submodules=no',
             '--', plan.remote, f'{plan.commit}^{{commit}}:{plan.remote_ref}', timeout=60,
             config=('-c', f'remote.{plan.remote}.mirror=false'))
    except GitError as exc:
        return 'outcome_unknown', f'Push not confirmed: {exc}. Check the remote; no retry was attempted.'
    return 'applied', f'Pushed {plan.commit} to {plan.remote}:{plan.remote_ref}.'
