"""Prepare reviewed Git commits without touching the real index or refs."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
from urllib.parse import urlsplit
from urllib.request import url2pathname

from editing.model import EditStatus, GitCommitPlan
from runtime.runtime_guard import require_runtime_write

MAX_FILES = 2000
MAX_REVIEW_BYTES = 100_000
_NETWORK_TIMEOUT = 60
_DIFF_OPTIONS = ('--no-ext-diff', '--no-textconv', '--no-color', '--no-renames')
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class GitError(ValueError):
    pass


def _git_prefix(command: list[str], repo: Path, env: dict[str, str], timeout: int,
                limit: int) -> tuple[int, bytes]:
    # A pipe keeps even a single huge patch bounded; one extra byte detects
    # overflow. Git diff runs without external diff drivers or a pager.
    with subprocess.Popen(command, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW) as process:
        expired = Event()

        def expire() -> None:
            expired.set()
            process.kill()

        timer = Timer(timeout, expire)
        timer.start()
        try:
            assert process.stdout is not None
            prefix = process.stdout.read(limit + 1)
            stopped = len(prefix) > limit and process.poll() is None
            if stopped:
                process.kill()
            code = process.wait()
        finally:
            timer.cancel()
            timer.join()
            if process.poll() is None:
                process.kill()
        if expired.is_set():
            raise subprocess.TimeoutExpired(command, timeout)
        return (0 if stopped else code), prefix


def _git(repo: Path, *args: str, env: dict[str, str] | None = None,
         data: bytes | None = None, timeout: int = 20, config: tuple[str, ...] = (),
         max_output: int | None = None) -> bytes:
    # Do not let inherited GIT_DIR, GIT_INDEX_FILE, etc. redirect this operation.
    proc_env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    proc_env.update(GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='never', GIT_OPTIONAL_LOCKS='0',
                    GIT_ALLOW_PROTOCOL='file:http:https:ssh:git', GIT_NO_LAZY_FETCH='1',
                    GIT_NO_REPLACE_OBJECTS='1')
    proc_env.update(env or {})
    command = ['git', '--no-pager', '--literal-pathspecs', '-c', 'core.fsmonitor=false',
               '-c', 'core.splitIndex=false', *config, *args]
    try:
        if max_output is None:
            result = subprocess.run(command, cwd=repo, env=proc_env, input=data, capture_output=True,
                                    timeout=timeout, check=False, creationflags=_NO_WINDOW)
            code, stdout = result.returncode, result.stdout
        else:
            code, stdout = _git_prefix(command, repo, proc_env, timeout, max_output)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f'Git {args[0]} timed out') from exc
    except OSError as exc:
        raise GitError(f'Could not start Git ({args[0]})') from exc
    if code != 0:
        # Do not echo remote output or URL credentials into pending/chat records.
        raise GitError(f'Git {args[0]} failed (exit {code})')
    return stdout


def _repo_dirs(location: Path) -> tuple[Path, Path, Path]:
    lines = _git(location.resolve(), 'rev-parse', '--path-format=absolute',
                 '--show-toplevel', '--git-dir', '--git-common-dir').splitlines()
    if len(lines) != 3:
        raise GitError('Could not resolve Git repository directories')
    return (
        Path(os.fsdecode(lines[0])).resolve(strict=True),
        Path(os.fsdecode(lines[1])),
        Path(os.fsdecode(lines[2])),
    )


def _branch(repo: Path) -> tuple[str, str, str, str, str]:
    try:
        branch = _git(repo, 'symbolic-ref', '--quiet', 'HEAD').decode().strip()
    except GitError as exc:
        raise GitError('Use a checked-out branch with an existing commit (not detached HEAD)') from exc
    if not branch.startswith('refs/heads/'):
        raise GitError('Configure a remote upstream branch before proposing a commit')
    raw = _git(repo, 'for-each-ref',
               '--format=%(objectname)%00%(upstream:remotename)%00%(upstream:remoteref)%00%(upstream)',
               branch).decode().rstrip('\r\n')
    if not raw:
        raise GitError('Use a checked-out branch with an existing commit (not detached HEAD)')
    fields = raw.split('\0')
    if (len(fields) != 4 or not fields[0]
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./-]*', fields[1])
            or not fields[2].startswith('refs/heads/') or not fields[3].startswith('refs/remotes/')):
        raise GitError('Configure a remote upstream branch before proposing a commit')
    return branch, fields[0], fields[1], fields[2], fields[3]


def _push_url(repo: Path, remote: str) -> str:
    urls = _git(repo, 'remote', 'get-url', '--push', '--all', '--', remote).decode().splitlines()
    if len(urls) != 1 or not urls[0] or not all(char.isprintable() for char in urls[0]):
        raise GitError('The upstream must have exactly one printable push URL')
    return urls[0]


def _display_url(url: str) -> str:
    if '://' not in url:
        return url  # A local path or scp-style SSH address.
    parts = urlsplit(url)
    return f'{parts.scheme}://{parts.netloc.rsplit("@", 1)[-1]}{parts.path}'


def _file_list(repo: Path, files: list[str]) -> list[str]:
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
        raise GitError(f'List 1–{MAX_FILES} explicit repository-relative files')
    result = []
    for name in files:
        if not isinstance(name, str) or not name or not all(c.isprintable() for c in name) or ':' in name:
            raise GitError('Use printable repository-relative file names (no drive prefixes)')
        parts = name.replace('\\', '/').split('/')
        if any(part.lower() in ('', '.', '..', '.git') for part in parts):
            raise GitError('Use explicit file paths under the repository root')
        path = repo
        for i, part in enumerate(parts):
            path /= part
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                break  # A tracked deletion can be selected.
            except OSError as exc:
                # Windows rejects wildcard characters and other invalid names at lstat.
                raise GitError(f'Cannot inspect the selected file path: {name}') from exc
            expected = stat.S_ISREG if i == len(parts) - 1 else stat.S_ISDIR
            if not expected(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
                raise GitError(f'Expected a regular file with no symlink/reparse components: {name}')
        result.append('/'.join(parts))
    if len({os.path.normcase(name) for name in result}) != len(result):
        raise GitError('List each file only once')
    return result


def _repo_ready(repo: Path, git_dir: Path, common_dir: Path) -> None:
    for marker in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply',
                   'sequencer', 'info/sparse-checkout'):
        if (git_dir / marker).exists():
            raise GitError('Finish any merge/rebase/sequencer operation or leave sparse checkout first')
    if common_dir != git_dir and (common_dir / 'info/sparse-checkout').exists():
        raise GitError('Finish any merge/rebase/sequencer operation or leave sparse checkout first')
    if _git(repo, 'ls-files', '--unmerged'):
        raise GitError('Resolve index conflicts before proposing a commit')


def _chunk_paths(files: list[str], max_chars: int = 12_000, max_items: int = 100) -> Iterator[list[str]]:
    chunk: list[str] = []
    chars = 0
    for name in files:
        # CreateProcess counts UTF-16 units, including quoting, escaping and
        # spaces between arguments. Leave ample room for fixed Git arguments.
        size = len(subprocess.list2cmdline([name]).encode('utf-16-le', errors='surrogatepass')) // 2 + 1
        if size > max_chars:
            raise GitError('A selected file path is too long to pass to Git')
        if len(chunk) >= max_items or chars + size > max_chars:
            yield chunk
            chunk, chars = [], 0
        chunk.append(name)
        chars += size
    if chunk:
        yield chunk


def _tree_entries(repo: Path, rev: str, files: list[str],
                  env: dict[str, str] | None = None) -> dict[str, str]:
    entries = {name: '' for name in files}
    for chunk in _chunk_paths(files):
        raw = _git(repo, 'ls-tree', '-r', '-t', '-z', rev, '--', *chunk, env=env)
        for record in raw.split(b'\0'):
            if not record:
                continue
            header, _, raw_path = record.partition(b'\t')
            path = os.fsdecode(raw_path)
            if path in entries:
                entries[path] = header.decode('ascii')
    return entries


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    if ancestor == descendant:
        return True
    try:
        _git(repo, 'merge-base', '--is-ancestor', ancestor, descendant)
    except GitError:
        return False
    return True


def _snapshot(repo: Path, base: str, files: list[str], env: dict[str, str]) -> str:
    _git(repo, 'read-tree', base, env=env)
    config = tuple(token for name in ('unspecified', 'unset', 'set') for token in (
        '-c', f'filter.{name}.clean=', '-c', f'filter.{name}.process=', '-c', f'filter.{name}.required=false',
    ))

    def check_filters(chunk: list[str]) -> None:
        attrs = _git(repo, 'check-attr', '-z', 'filter', '--', *chunk, env=env).split(b'\0')
        if any(value not in (b'unspecified', b'unset', b'set') for value in attrs[2::3]):
            raise GitError('Files with custom Git clean filters (including Git LFS) are not supported')

    chunks = list(_chunk_paths(files))
    for chunk in chunks:
        check_filters(chunk)
    attributes_changed = False
    for chunk in chunks:
        if attributes_changed:
            # Earlier chunks may have changed the index fallback for attributes.
            check_filters(chunk)
        _git(repo, 'add', '-A', '--', *chunk, env=env, config=config)
        attributes_changed |= any(name.rsplit('/', 1)[-1].lower() == '.gitattributes' for name in chunk)
    tree = _git(repo, 'write-tree', env=env).decode().strip()
    names = _git(repo, 'diff', '--name-only', '--no-renames', '-z', base, tree, '--', env=env)
    if {os.fsdecode(name) for name in names.split(b'\0') if name} != set(files):
        raise GitError('Each selected file must have a committable change; only exact file paths are supported')
    return tree


def _visible(text: str) -> str:
    return ''.join(c if c == '\n' or c.isprintable() else f'<U+{ord(c):04X}>' for c in text)


def _render_patch(patch: bytes) -> tuple[str, bool]:
    clipped = len(patch) > MAX_REVIEW_BYTES
    if clipped:
        # Discard the incomplete line before decoding (it may end mid-character).
        head, newline, _ = patch[:MAX_REVIEW_BYTES].rpartition(b'\n')
        patch = head + newline
    visible = _visible(patch.decode('utf-8', errors='backslashreplace')).encode('utf-8')
    if len(visible) > MAX_REVIEW_BYTES:
        head, newline, _ = visible[:MAX_REVIEW_BYTES].rpartition(b'\n')
        return (head + newline).decode('utf-8'), True
    return visible.decode('utf-8'), clipped


def _review_diff(repo: Path, base: str, tree: str, files: list[str], env: dict[str, str]) -> tuple[str, str]:
    def diff(*args: str, max_output: int | None = None) -> bytes:
        return _git(repo, 'diff', *_DIFF_OPTIONS, *args, base, tree, '--', env=env, max_output=max_output)

    fields = diff('--name-status', '-z').rstrip(b'\0').split(b'\0')
    statuses = {os.fsdecode(name): code.decode('ascii') for code, name in zip(fields[::2], fields[1::2])}
    if statuses.keys() != set(files):
        raise GitError('Git did not report change status for exactly the selected files')
    deleted = {name for name, code in statuses.items() if code == 'D'}
    added = sum(code == 'A' for code in statuses.values())
    total = len(files)
    file_label = 'file' if total == 1 else 'files'
    counts = f'{total} {file_label}: {total - added - len(deleted)} modified, {added} added, {len(deleted)} deleted'
    stat_text = diff('--stat=100,80').decode('utf-8', errors='backslashreplace')
    summary = (f'Files ({counts}):\n' + ''.join(f'  {statuses[name]} {name}\n' for name in files)
               + '\nDiffstat:\n' + stat_text)

    patch_args = ('--full-index', '--patch')
    mixed_deletions = 0 < len(deleted) < total
    too_large = False
    if mixed_deletions:
        # Each removed text line takes at least two patch bytes. If those
        # alone exceed the budget, skip generating the full patch altogether.
        removed_lines = 0
        for record in diff('--numstat', '-z').split(b'\0'):
            if record:
                _, removed, name = record.split(b'\t', 2)
                if removed.isdigit() and os.fsdecode(name) in deleted:
                    removed_lines += int(removed)
        too_large = removed_lines * 2 > MAX_REVIEW_BYTES

    excerpt, clipped = ('', True) if too_large else _render_patch(diff(*patch_args, max_output=MAX_REVIEW_BYTES))
    omitted = 0
    if clipped and mixed_deletions:
        omitted = len(deleted)
        # Lowercase d excludes deletions without passing another path list to Git.
        excerpt, _ = _render_patch(diff(*patch_args, '--diff-filter=d', max_output=MAX_REVIEW_BYTES))

    if clipped:
        deleted_label = 'file' if omitted == 1 else 'files'
        omission = (f' Full removal diffs for {omitted} deleted {deleted_label} omitted; see Files and Diffstat.'
                    if omitted else '')
        excerpt += (f'\n*** Diff preview truncated for display ({counts}).{omission}\n'
                    f'Approval remains cryptographically bound to the exact reviewed Git tree OID: {tree}. ***\n')
    return summary, excerpt


def _check_git_destinations(installation_root: Path | None, *paths: Path) -> None:
    for path in paths:
        require_runtime_write(path, installation_root)


def _check_local_push(repo: Path, url: str, installation_root: Path | None) -> None:
    """A local Git remote is another filesystem write destination."""
    if installation_root is None:
        return
    if url.lower().startswith('file://'):
        path = Path(url2pathname(urlsplit(url).path))
    elif Path(url).is_absolute() or ':' not in url.split('/', 1)[0]:
        path = Path(url).expanduser()  # Plain local path, not host:path or a network URL.
    else:
        return
    target = repo / path
    _check_git_destinations(installation_root, target, target / '.git')


def prepare_commit(location: Path, files: list[str], message: str, *,
                   installation_root: Path | None = None) -> tuple[Path, GitCommitPlan, str]:
    require_runtime_write(location, installation_root)
    if (not isinstance(message, str) or not message.strip() or len(message) > 4000
            or any(c not in '\r\n\t' and not c.isprintable() for c in message)):
        raise GitError('Provide a nonempty commit message of at most 4000 characters')
    message = message.replace('\r\n', '\n').replace('\r', '\n').rstrip('\n') + '\n'
    repo, git_dir, common_dir = _repo_dirs(location)
    _check_git_destinations(installation_root, repo, git_dir, common_dir)
    selected = _file_list(repo, files)
    _check_git_destinations(installation_root, *(repo / name for name in selected))
    _repo_ready(repo, git_dir, common_dir)
    branch, base, remote, ref, upstream = _branch(repo)
    if _git(repo, 'rev-parse', '--verify', upstream).decode().strip() != base:
        raise GitError('Synchronize the local branch with its upstream first; other commits will not be pushed')
    url = _push_url(repo, remote)
    _check_local_push(repo, url, installation_root)
    with TemporaryDirectory(prefix='agent-git-preview-') as tmp:
        temp = Path(tmp)
        objects = temp / 'objects'
        (objects / 'info').mkdir(parents=True)
        (objects / 'info' / 'alternates').write_bytes(os.fsencode((common_dir / 'objects').as_posix()) + b'\n')
        env = {'GIT_INDEX_FILE': str(temp / 'index'), 'GIT_OBJECT_DIRECTORY': str(objects)}
        tree = _snapshot(repo, base, selected, env)
        base_entries = _tree_entries(repo, base, selected, env=env)
        reviewed_entries = _tree_entries(repo, tree, selected, env=env)
        summary, excerpt = _review_diff(repo, base, tree, selected, env)
    plan = GitCommitPlan(
        selected, message, branch, remote, ref, hashlib.sha256(url.encode()).hexdigest(),
        base, tree, base_entries=base_entries, reviewed_entries=reviewed_entries,
    )
    preview = (f'COMMIT AND PUSH — approval runs Git with the backend account’s credentials.\n'
               f'Local branch: {branch}\nPush to: {remote} → {ref}\nRemote: {_display_url(url)}\n'
               f'Base: {base}\nReviewed tree: {tree}\n\n{summary}'
               f'\nCommit message:\n{message}\nReviewed diff:\n{excerpt}')
    return repo, plan, _visible(preview)


def _target(repo: Path, plan: GitCommitPlan, local_tip: str) -> str:
    branch, tip, remote, ref, _ = _branch(repo)
    url = _push_url(repo, remote)
    if ((branch, tip, remote, ref) != (plan.branch, local_tip, plan.remote, plan.remote_ref)
            or hashlib.sha256(url.encode()).hexdigest() != plan.url_sha256):
        raise GitError('Branch, HEAD or push destination changed after review')
    return url


def _resolve_apply_base(repo: Path, plan: GitCommitPlan) -> tuple[str, str]:
    branch, tip, remote, ref, _ = _branch(repo)
    url = _push_url(repo, remote)
    if ((branch, remote, ref) != (plan.branch, plan.remote, plan.remote_ref)
            or hashlib.sha256(url.encode()).hexdigest() != plan.url_sha256):
        raise GitError('Branch, HEAD or push destination changed after review')
    if tip != plan.base:
        # Allow applying on top of fast-forwarded disjoint commits on the same branch
        # only when every selected file still has the exact reviewed base state.
        if (not plan.base_entries or not plan.reviewed_entries
                or set(plan.base_entries) != set(plan.files)
                or set(plan.reviewed_entries) != set(plan.files)
                or not _is_ancestor(repo, plan.base, tip)):
            raise GitError('Branch, HEAD or push destination changed after review')
        if _tree_entries(repo, tip, plan.files) != plan.base_entries:
            raise GitError('Selected files changed on HEAD after review; propose again')
    return tip, url


def _changed_in_index(repo: Path, tree: str, files: list[str]) -> set[bytes]:
    changed: set[bytes] = set()
    for chunk in _chunk_paths(files):
        diff = _git(repo, 'diff', '--cached', '--name-only', '--no-renames', '-z', tree, '--', *chunk)
        changed.update(name for name in diff.split(b'\0') if name)
    return changed


def _verify_commit(repo: Path, plan: GitCommitPlan, commit: str, *,
                   expected_tree: str, expected_parent: str) -> None:
    raw = _git(repo, 'cat-file', 'commit', commit)
    head, _, message = raw.partition(b'\n\n')
    fields = [row for row in head.splitlines() if row.startswith((b'tree ', b'parent '))]
    if fields != [f'tree {expected_tree}'.encode(), f'parent {expected_parent}'.encode()] or message != plan.message.encode():
        raise GitError('Local commit does not match the reviewed tree, parent or message (possibly due to a Git hook)')


def apply_commit(repo: Path, plan: GitCommitPlan, *,
                 installation_root: Path | None = None) -> tuple[EditStatus, str]:
    """Execute one approved plan. Never retry or roll back a local commit."""
    commit: str | None = None
    commit_started = False
    push_started = False
    try:
        require_runtime_write(repo, installation_root)
        resolved_root, git_dir, common_dir = _repo_dirs(repo)
        _check_git_destinations(installation_root, resolved_root, git_dir, common_dir)
        if resolved_root != repo or _file_list(repo, plan.files) != plan.files:
            raise GitError('Repository or file paths changed after review')
        _check_git_destinations(installation_root, *(repo / name for name in plan.files))
        _repo_ready(repo, git_dir, common_dir)
        apply_base, url = _resolve_apply_base(repo, plan)
        _check_local_push(repo, url, installation_root)
        remote_tip = _git(repo, 'ls-remote', '--refs', '--exit-code', '--', url, plan.remote_ref,
                          timeout=_NETWORK_TIMEOUT)
        if remote_tip.splitlines() != [f'{apply_base}\t{plan.remote_ref}'.encode()]:
            raise GitError('Remote branch does not match current HEAD; fetch or synchronize and review again')
        index = git_dir / 'index'
        lock = index.with_name('index.lock')
        try:
            # Honor the same exclusive lock as Git while preserving the actual
            # index. Unrelated staged files are neither reset nor committed.
            lock.touch(exist_ok=False)
        except FileExistsError as exc:
            raise GitError('Git index is locked by another operation') from exc
        lock_owned = True
        try:
            with TemporaryDirectory(prefix='agent-git-commit-', dir=index.parent) as tmp:
                temp = Path(tmp)
                env = {'GIT_INDEX_FILE': str(temp / 'review-index')}
                tree = _snapshot(repo, apply_base, plan.files, env)
                if apply_base == plan.base:
                    if tree != plan.tree:
                        raise GitError('Selected file content or modes changed after review; propose again')
                elif _tree_entries(repo, tree, plan.files, env=env) != plan.reviewed_entries:
                    raise GitError('Selected file content or modes changed after review; propose again')
                if _changed_in_index(repo, apply_base, plan.files) & _changed_in_index(repo, tree, plan.files):
                    raise GitError('Selected files have different staged and working-tree changes; resolve partial staging first')
                preserved = temp / 'real-index'
                sync_env = {'GIT_INDEX_FILE': str(preserved)}
                if index.exists():
                    shutil.copyfile(index, preserved)
                else:
                    _git(repo, 'read-tree', apply_base, env=sync_env)
                for chunk in _chunk_paths(plan.files):
                    _git(repo, 'reset', '-q', tree, '--', *chunk, env=sync_env)
                _target(repo, plan, apply_base)
                commit_started = True
                _git(repo, 'commit', '--file=-', '--cleanup=verbatim', env=env, data=plan.message.encode())
                commit = _git(repo, 'rev-parse', '--verify', plan.branch).decode().strip()
                _verify_commit(repo, plan, commit, expected_tree=tree, expected_parent=apply_base)
                shutil.copyfile(preserved, lock)
                if index.exists():
                    shutil.copymode(index, lock)
                os.replace(lock, index)
                lock_owned = False
        finally:
            if lock_owned:
                lock.unlink(missing_ok=True)
        _target(repo, plan, commit)
        push_started = True
        # The lease demands the exact verified remote base; _verify_commit
        # proved that base is the new commit's sole parent, so this only allows
        # a fast-forward and never a history rewrite, even if the remote raced.
        _git(repo, 'push', '--porcelain', '--no-follow-tags', '--recurse-submodules=no',
             f'--force-with-lease={plan.remote_ref}:{apply_base}', '--', plan.remote, f'{commit}:{plan.remote_ref}',
             timeout=_NETWORK_TIMEOUT, config=('-c', f'remote.{plan.remote}.mirror=false'))
        return 'applied', f'Committed {commit} and pushed it to {plan.remote}:{plan.remote_ref}.'
    except (OSError, ValueError) as exc:
        if push_started:
            return 'outcome_unknown', f'Commit {commit} is local. Push not confirmed: {exc}. Check the remote; no retry was attempted.'
        if commit_started:
            return 'outcome_unknown', f'Commit may have been made locally ({commit or "check Git history"}); no push was attempted: {exc}.'
        return 'rejected', f'No commit or push: {exc}.'
