"""Read-only three-way evaluation and validation of untrusted Sandbox Git patches."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_git import _git_exe
from night_shifts.gate_b_profile import OID, PreviewError, collisions_key, portable
from night_shifts.gate_b_stage import SealedWorkspace
from night_shifts.git_checkout import GitCheckout, resolve_git_checkout

_HUNK = re.compile(rb'@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@(?: .*)?')
_C_ESCAPE = re.compile(rb'\\([0-3][0-7]{2}|["\\abfnrtv])')
_MODES = (b'100644', b'100755')
_MAX_MERGE_BYTES = 12 * 1024 * 1024
_MAX_EXCERPT = 16 * 1024
_TRUNCATED = '\n[Sandbox merge excerpt truncated]\n'
_NON_UTF8 = '[Sandbox merge content is not UTF-8]'
_APPLY = ('apply', '--whitespace=nowarn', '-')
_CHECK = ('apply', '--check', '--whitespace=nowarn', '-')
_CONFLICT_START = re.compile(rb'(?m)^<<<<<<< ours\r?$')
_CONFLICT_HUNK = re.compile(r'^<<<<<<< ours\n.*?(?:^>>>>>>> theirs$|\Z)', re.MULTILINE | re.DOTALL)
_REPORT_TRUNCATED = '[Sandbox conflict report truncated]'


@dataclass(frozen=True)
class MergeConflict:
    path: str
    base_content: str
    ours_content: str
    theirs_content: str
    conflict_text: str


@dataclass(frozen=True)
class MergeResult:
    ok: bool
    used_three_way: bool
    merged_files: dict[str, bytes | None]
    conflicts: list[MergeConflict]
    summary: str
    # Internal guard against host changes after preflight and before replacement.
    _preimages: dict[str, bytes | None] = field(default_factory=dict, repr=False, compare=False)
    # Frozen-only, for added files and explicit mode changes.
    _modes: dict[str, int] = field(default_factory=dict, repr=False, compare=False)


class SandboxApplyError(ValueError):
    pass


def _conflict_report_parts(conflicts: list[MergeConflict]) -> Iterator[str]:
    for conflict in conflicts:
        path = conflict.path.replace('\n', r'\n').replace('\t', r'\t')
        yield f'Conflicting file: {path}\n'
        text = conflict.conflict_text.replace('\r\n', '\n')
        truncated = text.endswith(_TRUNCATED)
        if truncated:
            # The byte-limited excerpt may have ended midway through a line.
            text = text.removesuffix(_TRUNCATED)
            text = text[:text.rfind('\n') + 1]
        found = False
        for hunk in _CONFLICT_HUNK.finditer(text):
            found = True
            yield hunk[0].rstrip('\n') + '\n'
        if not found:
            yield '[No diff3 hunk excerpt available]\n'
        if truncated:
            yield _TRUNCATED.lstrip('\n')


def format_conflict_report(conflicts: list[MergeConflict], *, max_chars: int = 8000) -> str:
    """Return plain-text diff3 excerpts, omitting unchanged context and capping the result at max_chars."""
    if max_chars <= 0:
        return ''
    parts: list[str] = []
    remaining = max_chars + 1  # The final newline is removed before returning.
    for part in _conflict_report_parts(conflicts):
        # Conflict bodies are untrusted, just like preview diffs.
        part = ''.join(c if c in '\n\t' or unicodedata.category(c) not in ('Cc', 'Cf', 'Zl', 'Zp')
                       else f'\\u{ord(c):04x}' for c in part)
        if len(part) > remaining:
            if max_chars < len(_REPORT_TRUNCATED):
                return '…'
            cutoff = max_chars - len(_REPORT_TRUNCATED)
            prefix = (''.join(parts) + part[:remaining])[:cutoff].rpartition('\n')[0]
            return f'{prefix}\n{_REPORT_TRUNCATED}' if prefix else _REPORT_TRUNCATED
        parts.append(part)
        remaining -= len(part)
    return ''.join(parts).rstrip('\n')


@dataclass(frozen=True)
class _Section:
    paths: tuple[str, ...]
    files: tuple[tuple[str, str], ...]  # (M/A/D, path); a copy reads but does not change its old path
    data: bytes
    old_blob: str | None
    text_edit: bool
    content_only: bool
    new_mode: bytes | None


def _path(value: str) -> str:
    parts = tuple(value.split('/'))
    # Portable rejects ADS, controls, traversal, drive paths and trailing dots/spaces.
    # Also refuse DOS short-name spellings, which can alias otherwise forbidden names.
    if any(part.casefold() == '.git' or re.search(r'~[0-9]+(?:\.|$)', part) for part in parts):
        raise SandboxApplyError('Reserved component in Sandbox apply path (.git or short-name alias)')
    try:
        return portable(parts)
    except PreviewError as exc:
        raise SandboxApplyError(str(exc)) from exc


def _git_path(raw: bytes, prefix: bytes = b'') -> str:
    if raw.startswith(b'"'):
        if not re.fullmatch(rb'"(?:[^"\\]|\\(?:[0-3][0-7]{2}|["\\abfnrtv]))*"', raw):
            raise SandboxApplyError('Malformed quoted Git patch path')

        def unquote(match: re.Match[bytes]) -> bytes:
            escape = match[1]
            if len(escape) == 3:
                return bytes([int(escape, 8)])
            return bytes([dict(zip(b'"\\abfnrtv', b'"\\\a\b\f\n\r\t\v'))[escape[0]]])

        raw = _C_ESCAPE.sub(unquote, raw[1:-1])
    if not raw.startswith(prefix):
        raise SandboxApplyError('Unexpected Git patch path prefix')
    return _path(raw[len(prefix):].decode('utf-8'))


def _diff_paths(header: bytes) -> tuple[str, str]:
    # Git C-quotes unusual paths, but does not quote ordinary spaces. Do not
    # guess when the delimiter itself occurs in a path and the split is ambiguous.
    if len(header) > 8256:
        raise SandboxApplyError('Oversized diff --git header')
    pairs = []
    for split in re.finditer(rb' (?="?b/)', header):
        try:
            pair = (_git_path(header[:split.start()], b'a/'), _git_path(header[split.end():], b'b/'))
        except (ValueError, PreviewError):
            continue
        pairs.append(pair)
        if len(pairs) > 1:
            raise SandboxApplyError('Ambiguous paths in diff --git header')
    if not pairs:
        raise SandboxApplyError('Unsafe or malformed paths in diff --git header')
    return pairs[0]


def _check_hunks(lines: list[bytes], i: int) -> None:
    # Consume the entire body, not just the first hunk. Otherwise git apply
    # could also recognize a second, headerless unified patch inside a section.
    while i < len(lines):
        match = _HUNK.fullmatch(lines[i])
        if match is None:
            raise SandboxApplyError('Malformed Git patch hunk header')
        old, new = (int(count or b'1') for count in match.groups())
        i += 1
        while old or new:
            if i >= len(lines) or lines[i][:1] not in (b' ', b'+', b'-'):
                raise SandboxApplyError('Malformed or truncated Git patch hunk')
            old -= lines[i][:1] != b'+'
            new -= lines[i][:1] != b'-'
            if old < 0 or new < 0:
                raise SandboxApplyError('Incorrect Git patch hunk line counts')
            i += 1
            if i < len(lines) and lines[i] == b'\\ No newline at end of file':
                i += 1


def _check_binary(lines: list[bytes], i: int) -> None:
    blocks = 0
    while i < len(lines):
        if blocks == 2 or not re.fullmatch(rb'(literal|delta) [0-9]+', lines[i]):
            raise SandboxApplyError('Malformed Git binary patch header')
        blocks += 1
        i += 1
        start = i
        while i < len(lines) and lines[i]:
            if not re.fullmatch(rb'[A-Za-z][!-~]{5,65}', lines[i]) or (len(lines[i]) - 1) % 5:
                raise SandboxApplyError('Malformed Git binary patch data')
            i += 1
        if i == start or i == len(lines):
            raise SandboxApplyError('Truncated Git binary patch')
        i += 1  # Required blank line between blocks (and after the final block).
    if not blocks:
        raise SandboxApplyError('Missing Git binary patch data')


def _section(data: bytes) -> _Section:
    lines = data[:-1].split(b'\n')
    old, new = _diff_paths(lines[0][len(b'diff --git '):])
    meta: dict[bytes, bytes] = {}
    keys = (b'old mode', b'new mode', b'new file mode', b'deleted file mode', b'index',
            b'similarity index', b'dissimilarity index', b'rename from', b'rename to', b'copy from', b'copy to')
    i = 1
    while i < len(lines):
        line = lines[i]
        key = next((key for key in keys if line.startswith(key + b' ')), None)
        if key is None:
            break
        value = line[len(key) + 1:]
        if key in meta or not value:
            raise SandboxApplyError('Duplicate or empty Git patch header')
        if key.endswith(b' mode') and value not in _MODES:
            raise SandboxApplyError('Unsafe Git patch mode (symlinks and submodules are not allowed)')
        if key == b'index' and not re.fullmatch(rb'[0-9a-f]{4,64}\.\.[0-9a-f]{4,64}(?: 100(?:644|755))?', value):
            raise SandboxApplyError('Malformed Git index header or unsafe mode')
        if key in (b'similarity index', b'dissimilarity index') and not re.fullmatch(rb'(?:100|[0-9]{1,2})%', value):
            raise SandboxApplyError('Malformed Git similarity header')
        meta[key] = value
        i += 1

    added, deleted = b'new file mode' in meta, b'deleted file mode' in meta
    mode_change = b'old mode' in meta
    if (mode_change != (b'new mode' in meta) or added and deleted or (added or deleted) and mode_change):
        raise SandboxApplyError('Inconsistent Git patch modes')
    move = None
    for kind in (b'rename', b'copy'):
        fr, to = meta.get(kind + b' from'), meta.get(kind + b' to')
        if fr is not None or to is not None:
            if (move is not None or fr is None or to is None or old == new or added or deleted
                    or (_git_path(fr), _git_path(to)) != (old, new)):
                raise SandboxApplyError('Inconsistent Git rename/copy paths')
            move = kind
    if move is None and old != new:
        raise SandboxApplyError('Git path change is missing rename/copy headers')

    def marker(line: bytes, label: bytes, prefix: bytes, path: str, absent: bool) -> bool:
        if not line.startswith(label):
            return False
        name = line[len(label):].removesuffix(b'\t')
        return name == b'/dev/null' if absent else _git_path(name, prefix) == path

    text = i < len(lines) and lines[i].startswith(b'--- ')
    if text:
        if (i + 2 >= len(lines) or not marker(lines[i], b'--- ', b'a/', old, added)
                or not marker(lines[i + 1], b'+++ ', b'b/', new, deleted)):
            raise SandboxApplyError('Git patch file markers do not match the diff header')
        _check_hunks(lines, i + 2)
    elif i < len(lines) and lines[i] == b'GIT binary patch' and b'index' in meta:
        _check_binary(lines, i + 1)
    elif i < len(lines) or not (added or deleted or mode_change or move):
        raise SandboxApplyError('Unsupported or malformed Git patch section')

    files: tuple[tuple[str, str], ...]
    if move == b'rename':
        files = (('D', old), ('A', new))
    else:
        files = (('A' if added or move else 'D' if deleted else 'M', new),)
    old_blob = meta[b'index'].split(b'..', 1)[0].decode('ascii') if b'index' in meta else None
    return _Section((old,) if old == new else (old, new), files, data, old_blob,
                    text and files == (('M', new),) and not mode_change,
                    not (move or deleted or mode_change) and meta.get(b'new file mode', b'100644') == b'100644',
                    meta.get(b'new mode', meta.get(b'new file mode')))


def _sections(data: bytes) -> list[_Section]:
    if not data:
        return []
    offsets = [match.start() for match in re.finditer(rb'(?m)^diff --git ', data)]
    if not offsets or offsets[0] != 0 or not data.endswith(b'\n') or b'\0' in data:
        raise SandboxApplyError('Expected complete diff --git sections')
    return [_section(data[start:end]) for start, end in zip(offsets, [*offsets[1:], len(data)])]


def _validate_paths(paths: Iterator[str]) -> None:
    prefixes: dict[str, str] = {}
    files = set()
    parents = set()
    for path in paths:
        if path in files:
            raise SandboxApplyError(f'Duplicate exported path: {path}')
        files.add(path)
        parts = path.split('/')
        for n in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:n])
            if prefixes.setdefault(collisions_key(prefix), prefix) != prefix:
                raise SandboxApplyError(f'Colliding exported path: {path}')
            if n < len(parts):
                parents.add(prefix)
    if files & parents:
        raise SandboxApplyError('An exported file cannot also be a destination directory')


@contextmanager
def _parent(root: Directory, path: str, *, create: bool = False) -> Iterator[tuple[Directory | None, str]]:
    *parts, name = path.split('/')
    current = root
    with ExitStack() as stack:
        for part in parts:
            if _stat(current, part, directory_type=True) is None:
                if not create:
                    yield None, name
                    return
                os.mkdir(_at(current, part), dir_fd=current.posix_fd)
            current = stack.enter_context(current.child(part))
        yield current, name


def _at(directory: Directory, name: str) -> Path | str:
    return name if directory.posix_fd is not None else directory.path / name


def _stat(directory: Directory, name: str, *, directory_type: bool = False) -> os.stat_result | None:
    try:
        info = os.stat(_at(directory, name), dir_fd=directory.posix_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    expected = stat.S_ISDIR if directory_type else stat.S_ISREG
    if (not expected(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
            or not directory_type and info.st_nlink != 1):
        raise SandboxApplyError(f'Unsafe link, reparse point or file type at {directory.path / name}')
    return info


_GIT_EOL_ALLOWLIST = {
    'core.autocrlf': frozenset({'true', 'false', 'input'}),
    'core.eol': frozenset({'lf', 'crlf', 'native'}),
}


def _git_eol_args(exe: Path, repo: GitCheckout) -> list[str]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR',
                              'USERPROFILE', 'HOME', 'HOMEDRIVE', 'HOMEPATH', 'XDG_CONFIG_HOME',
                              'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM'}}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='',
               GIT_COMMON_DIR=str(repo.common_dir))
    flags: list[str] = []
    for key, allowed in _GIT_EOL_ALLOWLIST.items():
        try:
            result = subprocess.run(
                [str(exe), '--no-pager', *repo.git_args(),
                 '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
                 'config', '--get', key],
                cwd=repo.work_tree, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=10,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            value = result.stdout.decode('ascii', errors='ignore').strip().lower()
            if value in allowed:
                flags.extend(('-c', f'{key}={value}'))
    return flags


def _git_run(exe: Path, cwd: Path, *args: str, repo: GitCheckout | None = None,
             patch: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR'}}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
               GIT_GRAFT_FILE=os.devnull, GIT_ALLOW_PROTOCOL='')
    # Do not discover a surrounding repository, even if TMPDIR is inside one.
    if repo is None:
        env['GIT_DIR'] = str(cwd / '.git')  # Deliberately nonexistent; skip repository discovery.
    command = [str(exe), '--no-pager', '--literal-pathspecs',
               '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
               '-c', 'core.protectNTFS=true', '-c', 'core.protectHFS=true', '-c', 'apply.ignoreWhitespace=no']
    if repo is not None:
        command.extend(repo.git_args())
        env['GIT_COMMON_DIR'] = str(repo.common_dir)
    return subprocess.run([*command, *args], cwd=cwd, env=env, input=patch,
                          stdin=subprocess.DEVNULL if patch is None else None,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=30,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def _git(repo: GitCheckout, *args: str, patch: bytes | None = None, git_exe: Path | None = None) -> bytes:
    exe = git_exe or _git_exe()
    eol_args = _git_eol_args(exe, repo)
    try:
        result = _git_run(exe, repo.work_tree, *eol_args, *args, repo=repo, patch=patch)
    except subprocess.TimeoutExpired as exc:
        raise SandboxApplyError(f'Git {args[0]} timed out for {repo.work_tree}') from exc
    if result.returncode:
        action = 'apply --check' if '--check' in args else args[0]
        raise SandboxApplyError(f'Git {action} failed for {repo.work_tree}; inspect the checkout for conflicts')
    return result.stdout


@contextmanager
def _scratch(repo: GitCheckout) -> Iterator[Path]:
    # In particular, a caller's TMPDIR must not cause preflight to create files
    # in the checkout. Passing dir explicitly also avoids tempfile's write probe.
    candidates = [os.environ.get(key) for key in ('TMPDIR', 'TEMP', 'TMP')]
    if os.name == 'nt':
        candidates += [str(Path(home) / 'Temp') for key in ('LOCALAPPDATA', 'SystemRoot')
                       if (home := os.environ.get(key))]
    else:
        candidates += ['/tmp', '/var/tmp']
    for candidate in filter(None, candidates):
        try:
            parent = Path(candidate).resolve(strict=True)
            if any(parent.is_relative_to(path) for path in (repo.work_tree, repo.git_dir, repo.common_dir)):
                continue
            directory = TemporaryDirectory(prefix='sandbox-merge-', dir=parent)
        except (OSError, RuntimeError):
            continue
        with directory as name:
            yield Path(name)
        return
    raise SandboxApplyError('No safe temporary directory is available outside the checkout')


def _merge_sections(patch: bytes) -> list[_Section]:
    if len(patch) > _MAX_MERGE_BYTES:
        raise SandboxApplyError('Git patch exceeds the Sandbox export byte budget')
    sections = _sections(patch)
    _validate_paths(path for section in sections for path in section.paths)
    return sections


def _check_paths(root: Directory, sections: list[_Section]) -> None:
    for section in sections:
        for path in section.paths:
            with _parent(root, path) as (parent, leaf):
                if parent is not None:
                    _stat(parent, leaf)


def _current_file(root: Directory, path: str) -> bytes | None:
    with _parent(root, path) as (parent, leaf):
        if parent is None or _stat(parent, leaf) is None:
            return None
        with parent.file(leaf) as stream:
            data = stream.read(_MAX_MERGE_BYTES + 1)
    if len(data) > _MAX_MERGE_BYTES:
        raise SandboxApplyError(f'Cannot merge {path}: host file exceeds the merge byte limit')
    return data


def _read_preimage(root: Directory, path: str) -> bytes:
    data = _current_file(root, path)
    if data is None:
        raise SandboxApplyError(f'Cannot merge {path}: host file is missing')
    return data


def _resolve_oid(exe: Path, repo: GitCheckout, revision: str) -> str | None:
    result = _git_run(exe, repo.work_tree, 'rev-parse', '--verify', '--end-of-options', revision, repo=repo)
    oid = result.stdout.decode('ascii', errors='replace').strip()
    return oid if result.returncode == 0 and OID.fullmatch(oid) else None


def _base_blob(exe: Path, repo: GitCheckout, section: _Section, commit: str | None) -> bytes:
    path = section.paths[0]
    oid = None
    if commit:
        tree = _git_run(exe, repo.work_tree, 'ls-tree', '-z', commit, '--', path, repo=repo)
        header, _, name = tree.stdout.partition(b'\t')
        fields = header.split()
        if tree.returncode == 0 and len(fields) == 3 and name == path.encode() + b'\0':
            mode, kind, blob = fields
            if mode not in _MODES or kind != b'blob':
                raise SandboxApplyError(f'Cannot merge {path}: base is not a regular file')
            oid = blob.decode('ascii')
    # Gate B normally records the exact base commit. The patch preimage ID also
    # lets us recover the base without it (or when the guest indexed different bytes).
    old_blob = section.old_blob
    if old_blob and (oid is None or not oid.startswith(old_blob)):
        oid = _resolve_oid(exe, repo, old_blob + '^{blob}')
    if not oid or not OID.fullmatch(oid):
        raise SandboxApplyError(f'Cannot merge {path}: patch base is unavailable locally')
    size = _git_run(exe, repo.work_tree, 'cat-file', '-s', oid, repo=repo)
    if size.returncode or not size.stdout.strip().isdigit() or int(size.stdout) > _MAX_MERGE_BYTES:
        raise SandboxApplyError(f'Cannot merge {path}: patch base is unavailable or too large')
    result = _git_run(exe, repo.work_tree, 'cat-file', 'blob', oid, repo=repo)
    if result.returncode or len(result.stdout) != int(size.stdout):
        raise SandboxApplyError(f'Cannot merge {path}: could not read patch base')
    return result.stdout


def _eol_for_merge(ours: bytes, base: bytes, theirs: bytes) -> tuple[bytes, bytes]:
    # Git blobs can be LF even when the working file is CRLF (attributes or
    # autocrlf). Only translate uniform inputs; preserve deliberate mixed EOLs.
    def style(data: bytes) -> bytes | None:
        lf, crlf = data.count(b'\n'), data.count(b'\r\n')
        if lf and not crlf:
            return b'\n'
        return b'\r\n' if crlf and crlf == lf else None

    our_style, base_style, their_style = map(style, (ours, base, theirs))
    if our_style and base_style and their_style in (base_style, None):
        if their_style is None and b'\n' in theirs:  # Mixed, not newline-free.
            return base, theirs
        return base.replace(base_style, our_style), theirs.replace(base_style, our_style)
    if our_style and not base and their_style:
        return base, theirs.replace(their_style, our_style)
    return base, theirs


def _excerpt(data: bytes, *, near: int = 0) -> str:
    if len(data) <= _MAX_EXCERPT:
        try:
            return data.decode('utf-8')
        except UnicodeError:
            return _NON_UTF8
    start = max(0, near - _MAX_EXCERPT // 4)
    return data[start:start + _MAX_EXCERPT - len(_TRUNCATED)].decode('utf-8', errors='replace') + _TRUNCATED


def _apply_in_scratch(exe: Path, scratch: Path, section: _Section, preimage: bytes | None,
                      *, base_mode: str = '100644') -> bytes | None:
    # Reconstruct only this section's postimage, with no host attributes,
    # config, filters, index or object store involved in the apply.
    with TemporaryDirectory(dir=scratch) as work:
        directory = Path(work)
        if preimage is not None:
            target = directory / section.paths[0]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(preimage)
            if os.name != 'nt' and base_mode == '100755':
                target.chmod(0o755)
        if _git_run(exe, directory, *_APPLY, patch=section.data).returncode:
            return None
        if section.files == (('D', section.paths[0]),):
            return b''  # The caller records an absent postimage for a successful deletion.
        path = section.paths[-1]
        target = directory / path
        if target.stat().st_size > _MAX_MERGE_BYTES:
            raise SandboxApplyError(f'Cannot merge {path}: patched file exceeds the merge byte limit')
        return target.read_bytes()


def _merge_edit(exe: Path, repo: GitCheckout, scratch: Path, section: _Section, ours: bytes,
                commit: str | None) -> tuple[bytes | MergeConflict, str]:
    path = section.paths[0]
    base = _base_blob(exe, repo, section, commit)
    theirs = _apply_in_scratch(exe, scratch, section, base)
    if theirs is None:
        raise SandboxApplyError(f'Cannot merge {path}: patch does not apply to its base')
    return _merge_contents(exe, scratch, path, ours, base, theirs, normalize_eol=True)


def _merge_contents(exe: Path, scratch: Path, path: str, ours: bytes, base: bytes, theirs: bytes,
                    *, normalize_eol: bool = False) -> tuple[bytes | MergeConflict, str]:
    if any(b'\0' in data for data in (ours, base, theirs)):
        raise SandboxApplyError(f'Cannot merge {path}: overlapping binary changes are not supported')
    if normalize_eol:
        base, theirs = _eol_for_merge(ours, base, theirs)
    for name, data in (('ours', ours), ('base', base), ('theirs', theirs)):
        (scratch / name).write_bytes(data)
    result = _git_run(exe, scratch, 'merge-file', '-p', '--diff3', '-L', 'ours', '-L', 'base', '-L', 'theirs',
                      '--', 'ours', 'base', 'theirs')
    if result.returncode == 0:
        return result.stdout, ''
    if not 1 <= result.returncode <= 127:
        raise SandboxApplyError(f'Cannot merge {path}: Git merge-file failed')
    first = _CONFLICT_START.search(result.stdout)
    near = first.start() if first else 0
    line = result.stdout.count(b'\n', 0, near) + 1
    count = result.returncode
    detail = f'{path} ({count}{"+" if count == 127 else ""} conflicting hunk(s), first near merged line {line})'
    return MergeConflict(path, _excerpt(base), _excerpt(ours), _excerpt(theirs), _excerpt(result.stdout, near=near)), detail


@dataclass(frozen=True)
class FrozenBaseline:
    snapshot: SealedWorkspace
    source: str

    def entry(self, path: str) -> dict | None:
        return self.snapshot.review.sources[self.source].entries.get(path)

    def read(self, path: str) -> bytes | None:
        entry = self.entry(path)
        if entry is None:
            return None
        if entry['kind'] != 'file' or entry['size'] > _MAX_MERGE_BYTES:
            raise SandboxApplyError(f'Cannot merge {path}: frozen base is not a file or exceeds the merge byte limit')
        with open_directory(self.snapshot.path / 'workspace' / self.source) as root:
            data = _current_file(root, path)
        if data is None or len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
            raise SandboxApplyError(f'Cannot merge {path}: frozen base differs from the approved snapshot')
        return data


def _evaluate_frozen_patch(root: Directory, repo: GitCheckout, sections: list[_Section],
                           baseline: FrozenBaseline, exe: Path) -> MergeResult:
    merged, preimages, modes, conflicts, details = {}, {}, {}, [], []
    total = 0
    used_three_way = False
    with _scratch(repo) as scratch:
        for section in sections:
            path, target = section.paths[0], section.paths[-1]
            addition = section.files == (('A', path),) and target == path
            base = baseline.read(path)
            if (base is None) != addition:
                raise SandboxApplyError(f'{path}: patch operation does not match the frozen file inventory')
            entry = baseline.entry(path)
            base_mode = entry['mode'] if entry is not None else '100644'
            ours = _current_file(root, path)
            if target != path and (baseline.entry(target) is not None or _current_file(root, target) is not None):
                raise SandboxApplyError(f'{target}: patch destination already exists')
            theirs = _apply_in_scratch(exe, scratch, section, base, base_mode=base_mode)
            if theirs is None:
                raise SandboxApplyError(f'Cannot merge {path}: patch does not apply to the frozen base')
            if section.content_only and not addition:
                if ours is None:
                    raise SandboxApplyError(f'Cannot merge {path}: host file is missing')
                if ours != base and ours != theirs:
                    assert base is not None
                    used_three_way = True
                    theirs, detail = _merge_contents(exe, scratch, path, ours, base, theirs)
                    if isinstance(theirs, MergeConflict):
                        conflicts.append(theirs)
                        details.append(detail)
                        continue
            elif ours != base:
                raise SandboxApplyError(f'{path}: host differs from the frozen base; requires manual review')
            if addition or target != path or section.new_mode is not None:
                mode = section.new_mode or base_mode.encode('ascii')
                modes[target] = 0o755 if mode == b'100755' else 0o644
            if ('D', path) in section.files:
                merged[path], preimages[path] = None, ours
            if section.files != (('D', path),):
                merged[target], preimages[target] = theirs, ours if target == path else None
            total += len(theirs) + len(ours or b'')
            if total > 2 * _MAX_MERGE_BYTES:
                raise SandboxApplyError('Merged files exceed the merge byte budget')
    if conflicts:
        return MergeResult(False, True, {}, conflicts, '3-way merge failed: ' + '; '.join(details))
    status = '3-way merged cleanly against the frozen snapshot' if used_three_way else 'clean frozen snapshot patch apply'
    return MergeResult(True, used_three_way, merged, [], status, preimages, modes)

def _failed(summary: str, *, used_three_way: bool = False) -> MergeResult:
    return MergeResult(False, used_three_way, {}, [], summary)


def try_three_way_merge_patch(repo_root: Path, patch_bytes: bytes, *, base_revision: str | None = None,
                              git_exe: Path | None = None, baseline: FrozenBaseline | None = None) -> MergeResult:
    """Check a patch without writes to the host, then merge any rejected text edits.

    Sections that still pass strict apply are left to the caller, including
    non-overlapping creates/deletes/renames, mode changes, and binary patches.
    A failed result must never be applied, even if some of its paths merged.
    """
    try:
        with open_directory(repo_root) as root, resolve_git_checkout(root, error=SandboxApplyError) as repo:
            return _evaluate_patch(root, repo, patch_bytes, base_revision=base_revision, git_exe=git_exe, baseline=baseline)
    except SandboxApplyError as exc:
        return _failed(str(exc))
    except (OSError, PreviewError, ValueError):
        return _failed('Could not safely read the Git checkout')


def _evaluate_patch(root: Directory, repo: GitCheckout, patch_bytes: bytes, *, base_revision: str | None = None,
                    git_exe: Path | None = None, baseline: FrozenBaseline | None = None) -> MergeResult:
    used_three_way = False
    try:
        exe = git_exe or _git_exe()
        if not exe.is_absolute():
            raise SandboxApplyError('Git executable must be an absolute path')
        sections = _merge_sections(patch_bytes)
        _check_paths(root, sections)
        if baseline is not None:
            return _evaluate_frozen_patch(root, repo, sections, baseline, exe)
        try:
            if sections:
                _git(repo, *_CHECK, patch=patch_bytes, git_exe=exe)
            return MergeResult(True, False, {}, [], 'clean patch apply')
        except SandboxApplyError:
            used_three_way = True
        merged, preimages, conflicts, details = {}, {}, [], []
        total = 0
        commit = _resolve_oid(exe, repo, base_revision + '^{commit}') if base_revision else None
        with _scratch(repo) as scratch:
            for section in sections:
                # A single-section patch already failed this exact check.
                if len(sections) > 1:
                    try:
                        _git(repo, *_CHECK, patch=section.data, git_exe=exe)
                        continue
                    except SandboxApplyError:
                        pass
                path = section.paths[0]
                if not section.text_edit:
                    details.append(f'{path} (not a regular text modification; requires manual review)')
                    continue
                try:
                    ours = _read_preimage(root, path)
                    result, detail = _merge_edit(exe, repo, scratch, section, ours, commit)
                except SandboxApplyError as exc:
                    details.append(str(exc))
                    continue
                if isinstance(result, MergeConflict):
                    conflicts.append(result)
                    details.append(detail)
                else:
                    total += len(result) + len(ours)
                    if total > 2 * _MAX_MERGE_BYTES:
                        raise SandboxApplyError('Merged files exceed the merge byte budget')
                    merged[path], preimages[path] = result, ours
        if details:
            return MergeResult(False, True, merged, conflicts, '3-way merge failed: ' + '; '.join(details))
        if not merged:
            # Never discard a failed whole-patch check just because its
            # sections passed separately.
            return _failed('Git apply --check failed for the combined patch', used_three_way=True)
        remaining = [s.data for s in sections if s.paths[0] not in merged]
        if len(remaining) > 1:
            _git(repo, *_CHECK, patch=b''.join(remaining), git_exe=exe)
        return MergeResult(True, True, merged, [], '3-way merged cleanly: ' + ', '.join(merged), preimages)
    except SandboxApplyError as exc:
        return _failed(str(exc), used_three_way=used_three_way)
    except (OSError, PreviewError, ValueError, subprocess.TimeoutExpired, RecursionError):
        return _failed('Could not safely read the Git patch or checkout', used_three_way=used_three_way)


def merge_job_patches_in_memory(repo_root: Path, job_patches: list[tuple[str, str | None, bytes]]) -> MergeResult:
    """Evaluate jobs in order and return the combined file contents.

    Each job starts from its own patch base, with earlier jobs' results as ours.
    Stops at the first failed job. This byte-map helper does not represent file
    metadata or deletions; use ordinary Sandbox apply for those changes.
    """
    merged: dict[str, bytes] = {}
    job_id = ''
    used_three_way = False
    try:
        exe = _git_exe()
        jobs = [(job_id, revision, _merge_sections(patch)) for job_id, revision, patch in job_patches]
        _validate_paths(iter(dict.fromkeys(path for _, _, sections in jobs for s in sections for path in s.paths)))
        with (open_directory(repo_root) as root, resolve_git_checkout(root, error=SandboxApplyError) as repo,
              _scratch(repo) as scratch):
            total = 0
            for job_id, revision, sections in jobs:
                commit = _resolve_oid(exe, repo, revision + '^{commit}') if revision else None
                conflicts, details = [], []
                for section in sections:
                    path = section.paths[0]
                    if not section.content_only:
                        raise SandboxApplyError(f'{path}: batch merge cannot represent deletions or file metadata changes')
                    ours = merged[path] if path in merged else _current_file(root, path)
                    if section.files[0][0] == 'A':
                        if ours is not None:
                            raise SandboxApplyError(f'{path}: batch addition would overwrite an existing file')
                    elif ours is None:
                        raise SandboxApplyError(f'{path}: batch modification targets a missing file')
                    result = _apply_in_scratch(exe, scratch, section, ours)
                    if result is None:
                        if not section.text_edit or ours is None:
                            raise SandboxApplyError(f'{path}: patch does not apply to the batch contents')
                        used_three_way = True
                        result, detail = _merge_edit(exe, repo, scratch, section, ours, commit)
                    else:
                        detail = ''
                    if isinstance(result, MergeConflict):
                        conflicts.append(result)
                        details.append(detail)
                        continue
                    total += len(result) - len(merged.get(path, b''))
                    if total > _MAX_MERGE_BYTES:
                        raise SandboxApplyError('Merged files exceed the merge byte budget')
                    merged[path] = result
                if conflicts:
                    return MergeResult(False, True, {}, conflicts, f'Job {job_id}: ' + '; '.join(details))
        return MergeResult(True, used_three_way, merged, [], f'Merged {len(jobs)} job patch(es) in memory')
    except SandboxApplyError as exc:
        return _failed(f'Batch merge{f" for job {job_id}" if job_id else ""}: {exc}', used_three_way=used_three_way)
    except (OSError, PreviewError, ValueError, subprocess.TimeoutExpired, RecursionError):
        return _failed('Could not safely read the batch patches or checkout', used_three_way=used_three_way)
