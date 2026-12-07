"""Review and apply a digest-bound selection of untrusted Sandbox exports."""
from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import unicodedata
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from editing.model import EditStatus, SandboxApplyPlan
from editing.sandbox_job import configured_credentials
from night_shifts.gate_b_files import Directory, open_directory
from night_shifts.gate_b_git import _git_exe
from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_profile import (
    OID,
    PreviewError,
    Source,
    collisions_key,
    parse_profile,
    portable,
)
from night_shifts.sandbox_queue import SandboxJob, SandboxQueue
from night_shifts.sandbox_runner import default_queue_db_path

# Match Gate B's export byte budget. The preview budget only limits the diff,
# never the file list or the bytes covered by the approval digest.
_MAX_PAYLOAD = 12 * 1024 * 1024
_MAX_SUMMARY = 2 * 1024 * 1024
_MAX_PREVIEW = 128 * 1024
_HUNK = re.compile(rb'@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@(?: .*)?')
_C_ESCAPE = re.compile(rb'\\([0-3][0-7]{2}|["\\abfnrtv])')
_MODES = (b'100644', b'100755')


class SandboxApplyError(ValueError):
    pass


@dataclass(frozen=True)
class _Section:
    paths: tuple[str, ...]
    files: tuple[tuple[str, str], ...]  # (M/A/D, path); a copy reads but does not change its old path
    data: bytes


@dataclass(frozen=True)
class _Selection:
    source: Source
    revision: str | None
    sections: list[_Section]
    writes: dict[str, bytes]
    deletes: list[str]

    @property
    def patch(self) -> bytes:
        return b''.join(section.data for section in self.sections)

    def paths(self) -> Iterator[str]:
        for section in self.sections:
            yield from section.paths
        yield from self.writes
        yield from self.deletes


def _redact(text: str) -> str:
    for secret in configured_credentials():
        text = text.replace(secret, '[redacted]')
    return text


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


def _strings(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SandboxApplyError(f'{label} must be a list of strings')
    return list(value)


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

    if i < len(lines) and lines[i].startswith(b'--- '):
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
    return _Section((old,) if old == new else (old, new), files, data)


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


def _load_job(db: Path, job_id: str) -> SandboxJob:
    if not isinstance(job_id, str) or not db.is_file():
        raise SandboxApplyError('Unknown Sandbox job')
    job = SandboxQueue(db, read_only=True).get(job_id)
    if job is None:
        raise SandboxApplyError('Unknown Sandbox job')
    if job.status not in ('completed', 'cancelled', 'failed'):
        raise SandboxApplyError('Wait for the Sandbox job to finish before proposing an apply')
    return job


def _records(directory: Directory, job: SandboxJob, writable: dict[str, Source]) -> dict[str, dict[str, Any]]:
    with directory.file('summary.json') as stream:
        data = stream.read(_MAX_SUMMARY + 1)
    if len(data) > _MAX_SUMMARY:
        raise SandboxApplyError('Sandbox review summary exceeds the size limit')
    summary = json.loads(data.decode('utf-8'))
    if (not isinstance(summary, dict) or summary.get('job_id') != job.job_id
            or summary.get('preview_sha256') != job.request.preview_sha256):
        raise SandboxApplyError('Review summary does not match the approved job')
    records = summary.get('sources')
    if not isinstance(records, list) or len(records) != len(writable):
        raise SandboxApplyError('Review summary does not match the approved writable sources')
    indexed: dict[str, dict[str, Any]] = {}
    for item in records:
        name = item.get('source') if isinstance(item, dict) else None
        if (not isinstance(name, str) or name not in writable or name in indexed
                or item.get('kind') != writable[name].kind):
            raise SandboxApplyError('Review summary does not match the approved writable sources')
        indexed[name] = item
    return indexed


def _filter_files(files: list[str], available: dict[str, set[str]]) -> tuple[list[str], dict[str, set[str]]]:
    selected: dict[str, set[str]] = {name: set() for name in available}
    normalized = []
    for value in files:
        name, sep, raw = value.partition(':')
        path = _path(raw if sep else name)
        if not sep:
            matches = [key for key, paths in available.items() if path in paths]
            if len(matches) > 1:
                raise SandboxApplyError(f'Ambiguous file {path}; use source:{path}')
            name = matches[0] if matches else ''
        if name not in available or path not in available[name]:
            raise SandboxApplyError(f'File not present in the selected exports: {value!r}')
        if path in selected[name]:
            raise SandboxApplyError(f'Duplicate file filter: {value!r}')
        normalized.append(f'{name}:{path}' if sep else path)
        selected[name].add(path)
    return normalized, selected


def _read_selection(job: SandboxJob, sources: list[str] | None, files: list[str] | None,
                    allow_overwrite: bool) -> tuple[list[_Selection], list[str]]:
    if type(allow_overwrite) is not bool:
        raise SandboxApplyError('allow_overwrite must be a boolean')
    profile = parse_profile(job.request.profile_json.encode('ascii'))
    writable = {source.name: source for source in profile.sources if source.access == 'writable'}
    names = list(writable) if sources is None else _strings(sources, 'sources')
    filters = [] if files is None else _strings(files, 'files')
    if len(set(names)) != len(names) or any(name not in writable for name in names):
        raise SandboxApplyError('sources contains an unknown, duplicate or non-writable source')
    if not names:
        raise SandboxApplyError('Nothing to apply: no writable sources selected')
    preview = json.loads(job.request.preview_summary_json)
    preview_sources = preview.get('sources', [])
    if not isinstance(preview_sources, list):
        raise SandboxApplyError('Invalid job preview summary')
    revisions = {item['name']: item['revision'] for item in preview_sources
                 if isinstance(item, dict) and isinstance(item.get('name'), str)
                 and isinstance(item.get('revision'), str) and OID.fullmatch(item['revision'])}

    budget = _MAX_PAYLOAD

    def read(directory: Directory, name: str) -> bytes:
        nonlocal budget
        with directory.file(name) as stream:
            content = stream.read(budget + 1)
        budget -= len(content)
        if budget < 0:
            raise SandboxApplyError('Sandbox review payload exceeds the export byte budget')
        return content

    selections = []
    with open_directory(job.request.review_dir) as root, root.child('sources') as exported:
        records = _records(root, job, writable)
        inventory = {}
        available = {}
        for name in names:
            source, item = writable[name], records[name]
            sections, deletes = [], []
            if source.kind == 'git':
                if item.get('patch_file') != f'sources/{name}/changes.patch':
                    raise SandboxApplyError('Unexpected Git patch export path')
                with exported.child(name) as source_dir:
                    sections = _sections(read(source_dir, 'changes.patch'))
                writes = [_path(path) for path in _strings(item.get('untracked_files'), 'untracked_files')]
            else:
                # A folder may export only deletions, but its directory must still be present and safe.
                with exported.child(name):
                    writes = [_path(path) for path in _strings(item.get('changed_files'), 'changed_files')]
                deletes = [_path(path) for path in _strings(item.get('deleted_files'), 'deleted_files')]
            paths = [*(path for section in sections for path in section.paths), *writes, *deletes]
            _validate_paths(iter(paths))
            available[name] = set(paths)
            inventory[name] = sections, writes, deletes

        normalized, selected = _filter_files(filters, available)
        for name in names:
            source = writable[name]
            sections, writes, deletes = inventory[name]
            if filters:
                wanted = selected[name]
                for section in sections:
                    if wanted.intersection(section.paths) and not wanted.issuperset(section.paths):
                        raise SandboxApplyError('Select both paths of a Git rename or copy')
                sections = [section for section in sections if wanted.issuperset(section.paths)]
                writes = [path for path in writes if path in wanted]
                deletes = [path for path in deletes if path in wanted]
            payload = {}
            if writes:
                with (exported.child(name) as source_dir,
                      source_dir.child('untracked' if source.kind == 'git' else 'changed') as files_dir):
                    for path in sorted(writes):
                        with _parent(files_dir, path) as (parent, leaf):
                            if parent is None:
                                raise SandboxApplyError(f'Missing exported file: {name}:{path}')
                            payload[path] = read(parent, leaf)
            revision = revisions.get(name, None if source.revision == 'HEAD' else source.revision)
            selections.append(_Selection(source, revision, sections, payload, sorted(deletes)))
    if not any(sel.sections or sel.writes or sel.deletes for sel in selections):
        raise SandboxApplyError('Nothing to apply in the selected Sandbox exports')
    return selections, normalized


def _bundle_digest(job: SandboxJob, selections: list[_Selection], allow_overwrite: bool) -> str:
    # Hash exact bytes separately to keep the canonical manifest compact. Source
    # order and target binding are part of the approval; JSON object order is not.
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    return digest(canonical({
        'job_id': job.job_id, 'preview_sha256': job.request.preview_sha256, 'allow_overwrite': allow_overwrite,
        'sources': [{'name': sel.source.name, 'kind': sel.source.kind, 'target': str(sel.source.path),
                     'revision': sel.revision, 'patch_sha256': digest(sel.patch),
                     'writes': {path: digest(content) for path, content in sel.writes.items()},
                     'deletes': sel.deletes} for sel in selections],
    }))


_GIT_EOL_ALLOWLIST = {
    'core.autocrlf': frozenset({'true', 'false', 'input'}),
    'core.eol': frozenset({'lf', 'crlf', 'native'}),
}


def _git_eol_args(exe: Path, root: Path) -> list[str]:
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR',
                              'USERPROFILE', 'HOME', 'HOMEDRIVE', 'HOMEPATH', 'XDG_CONFIG_HOME',
                              'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM', 'GIT_CONFIG_NOSYSTEM'}}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='')
    flags: list[str] = []
    for key, allowed in _GIT_EOL_ALLOWLIST.items():
        try:
            result = subprocess.run(
                [str(exe), '--no-pager', f'--git-dir={root / ".git"}',
                 '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
                 'config', '--get', key],
                cwd=root, env=env, stdin=subprocess.DEVNULL,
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


def _git(root: Path, *args: str, patch: bytes | None = None) -> bytes:
    exe = _git_exe()
    eol_args = _git_eol_args(exe, root)
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR'}}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1',
               GIT_NO_REPLACE_OBJECTS='1', GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
               GIT_GRAFT_FILE=os.devnull, GIT_ALLOW_PROTOCOL='')
    command = [str(exe), '--no-pager', '--literal-pathspecs', f'--git-dir={root / ".git"}', f'--work-tree={root}',
               '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull,
               '-c', 'core.protectNTFS=true', '-c', 'core.protectHFS=true', '-c', 'apply.ignoreWhitespace=no',
               *eol_args, *args]
    try:
        result = subprocess.run(command, cwd=root, env=env, input=patch,
                                stdin=subprocess.DEVNULL if patch is None else None,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, timeout=30,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except subprocess.TimeoutExpired as exc:
        raise SandboxApplyError(f'Git {args[0]} timed out for {root}') from exc
    if result.returncode:
        action = 'apply --check' if '--check' in args else args[0]
        raise SandboxApplyError(f'Git {action} failed for {root}; inspect the checkout for conflicts')
    return result.stdout


def _destinations(root: Directory, sel: _Selection, allow_overwrite: bool) -> dict[str, os.stat_result | None]:
    existing = {}
    for path in sel.paths():
        with _parent(root, path) as (parent, leaf):
            info = _stat(parent, leaf) if parent is not None else None
        if info is not None and sel.source.kind == 'git' and path in sel.writes and not allow_overwrite:
            raise SandboxApplyError(f'Untracked export would overwrite existing host file: {sel.source.name}:{path}')
        existing[path] = info
    return existing


def _file_diff(root: Directory, path: str, info: os.stat_result | None, data: bytes | None) -> str:
    prefix = f'diff --git a/{path} b/{path}\n'
    old_name, new_name = ('/dev/null' if info is None else f'a/{path}'), ('/dev/null' if data is None else f'b/{path}')
    headers = f'--- {old_name}\n+++ {new_name}\n'
    if info is None and data is None:
        return prefix + '[already absent]\n'
    # Bound both the host read and the cost of producing a synthetic diff.
    if (info.st_size if info is not None else 0) + len(data or b'') > _MAX_PREVIEW:
        return prefix + '[file diff truncated: content exceeds preview limit]\n'
    old = b''
    if info is not None:
        with _parent(root, path) as (parent, leaf):
            if parent is None:
                raise SandboxApplyError(f'Host file changed during review: {path}')
            with parent.file(leaf) as stream:
                old = stream.read(_MAX_PREVIEW + 1)
    if len(old) + len(data or b'') > _MAX_PREVIEW:
        return prefix + '[file diff truncated: content exceeds preview limit]\n'
    try:
        if b'\0' in old or b'\0' in (data or b''):
            return prefix + f'[binary file, {len(old if data is None else data)} bytes]\n'
        before = old.decode('utf-8').splitlines(keepends=True)
        after = (data or b'').decode('utf-8').splitlines(keepends=True)
    except UnicodeError:
        return prefix + f'[binary file, {len(old if data is None else data)} bytes]\n'
    if len(before) * len(after) > 4_000_000:
        return prefix + '[file diff truncated: too many lines to compare]\n'
    diff = difflib.unified_diff(before, after, fromfile=old_name, tofile=new_name)
    return prefix + (''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                             for line in diff) or headers)


class _Preview:
    def __init__(self) -> None:
        self.files: list[str] = []
        self.counts: Counter[str] = Counter()
        self.warnings: list[str] = []
        self.diffs: list[str] = []
        self.remaining = _MAX_PREVIEW

    def file(self, status: str, path: str) -> None:
        self.files.append(f'{status} {path}')
        self.counts[status] += 1

    def diff(self, text: str) -> None:
        if self.remaining < 0:
            return
        # Escape untrusted terminal controls (including embedded bidi controls).
        text = ''.join(c if c in '\n\t' or unicodedata.category(c) not in ('Cc', 'Cf', 'Zl', 'Zp') else f'\\u{ord(c):04x}'
                       for c in _redact(text))
        data = text.encode('utf-8')
        if len(data) > self.remaining:
            prefix = data[:self.remaining].rsplit(b'\n', 1)
            if len(prefix) > 1:
                self.diffs.append(prefix[0].decode('utf-8') + '\n')
            self.diffs.append('\n[Preview diff truncated; the complete file list and bundle SHA-256 are above.]\n')
            self.remaining = -1
        else:
            self.diffs.append(text)
            self.remaining -= len(data)

    def render(self, plan: SandboxApplyPlan, selections: list[_Selection]) -> str:
        counts = ' / '.join(f'{self.counts[kind]} {kind}' for kind in ('M', 'A', 'D'))
        header = ['Sandbox apply', f'Job ID: {plan.job_id}', f'Bundle SHA-256: {plan.bundle_sha256}',
                  f'Files: {counts}', f'Allow untracked overwrite: {str(plan.allow_overwrite).lower()}',
                  'Untrusted Sandbox output. Approval updates only the host working trees; no staging or commits.',
                  *(f'Target {sel.source.name}: {sel.source.path}' for sel in selections),
                  *(f'WARNING: {warning}' for warning in self.warnings), '', *self.files, '', '']
        return _redact('\n'.join(header) + ''.join(self.diffs))


def _preflight(selections: list[_Selection], allow_overwrite: bool, preview: _Preview | None = None) -> None:
    # Sources can be nested, but their selected destinations must not collide.
    _validate_paths((sel.source.path / path).as_posix() for sel in selections for path in sel.paths())
    for sel in selections:
        source = sel.source
        _path('/'.join(source.path.parts[1:]))
        with open_directory(source.path) as root:
            existing = _destinations(root, sel, allow_overwrite)
            if source.kind == 'git':
                with root.child('.git'):
                    if sel.sections:
                        _git(root.path, 'apply', '--check', '--whitespace=nowarn', '-', patch=sel.patch)
                    if preview is not None and existing:
                        _git_warnings(preview, sel, existing)
            if preview is not None:
                _preview_source(preview, root, sel, existing)


def _git_warnings(preview: _Preview, sel: _Selection, existing: dict[str, os.stat_result | None]) -> None:
    root = sel.source.path
    head = _git(root, 'rev-parse', '--verify', 'HEAD').decode('ascii').strip()
    if sel.revision and sel.revision != head:
        preview.warnings.append(f'{sel.source.name}: HEAD moved from {sel.revision} to {head}.')
    changed = _git(root, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all',
                   '--ignore-submodules=all')
    # On Windows and case-insensitive filesystems porcelain may use a different
    # spelling for the same file. Match conservatively using portable keys.
    touched = {collisions_key(path): path for path in existing}
    for record in changed.split(b'\0'):
        path = touched.get(collisions_key(os.fsdecode(record[3:])))
        if path is not None:
            preview.warnings.append(f'{sel.source.name}:{path} has local uncommitted changes.')


def _preview_source(preview: _Preview, root: Directory, sel: _Selection,
                    existing: dict[str, os.stat_result | None]) -> None:
    name = sel.source.name
    if not existing:
        return
    preview.diff(f'### {name}\n')
    for section in sel.sections:
        for status, path in section.files:
            preview.file(status, f'{name}:{path}')
        preview.diff(section.data.decode('utf-8', errors='replace'))
    if sel.source.kind == 'folder':
        preview.warnings.append(f'{name}: folder replacements/deletions have no Git conflict check.')
    for path, data in sel.writes.items():
        info = existing[path]
        preview.file('M' if info is not None else 'A', f'{name}:{path}')
        if info is not None:
            preview.warnings.append(f'{name}:{path} will overwrite an existing host file.')
        if preview.remaining >= 0:
            preview.diff(_file_diff(root, path, info, data))
    for path in sel.deletes:
        preview.file('D', f'{name}:{path}')
        if preview.remaining >= 0:
            preview.diff(_file_diff(root, path, existing[path], None))


def _write(root: Directory, path: str, data: bytes, *, overwrite: bool) -> None:
    with _parent(root, path, create=True) as (parent, leaf):
        assert parent is not None
        info = _stat(parent, leaf)
        if info is not None and not overwrite:
            raise SandboxApplyError('Untracked export destination appeared during apply')
        name = f'.sandbox-apply-{uuid4().hex}.tmp' if overwrite else leaf
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
        fd = os.open(_at(parent, name), flags, 0o666, dir_fd=parent.posix_fd)
        try:
            with os.fdopen(fd, 'wb') as stream:
                if overwrite and info is not None and os.name != 'nt':
                    os.fchmod(stream.fileno(), info.st_mode & 0o777)
                stream.write(data)
            if overwrite:
                _stat(parent, leaf)
                os.replace(_at(parent, name), _at(parent, leaf), src_dir_fd=parent.posix_fd, dst_dir_fd=parent.posix_fd)
        finally:
            if overwrite:
                try:
                    os.unlink(_at(parent, name), dir_fd=parent.posix_fd)
                except FileNotFoundError:
                    pass


def _delete(root: Directory, path: str) -> None:
    with _parent(root, path) as (parent, leaf):
        if parent is not None and _stat(parent, leaf) is not None:
            os.unlink(_at(parent, leaf), dir_fd=parent.posix_fd)


def prepare_sandbox_apply(job_id: str, *, sources: list[str] | None = None, files: list[str] | None = None,
                          allow_overwrite: bool = False) -> tuple[Path, SandboxApplyPlan, str]:
    db = default_queue_db_path()
    job = _load_job(db, job_id)
    selections, normalized = _read_selection(job, sources, files, allow_overwrite)
    plan = SandboxApplyPlan(job.job_id, job.request.preview_sha256, _bundle_digest(job, selections, allow_overwrite),
                            str(db), str(job.request.review_dir), [sel.source.name for sel in selections],
                            normalized, allow_overwrite)
    preview = _Preview()
    _preflight(selections, allow_overwrite, preview)
    return selections[0].source.path, plan, preview.render(plan, selections)


def apply_sandbox_apply(plan: SandboxApplyPlan) -> tuple[EditStatus, str]:
    try:
        job = _load_job(Path(plan.queue_db_path), plan.job_id)
        if (str(job.request.review_dir) != plan.review_dir
                or not hmac.compare_digest(job.request.preview_sha256, plan.preview_sha256)):
            raise SandboxApplyError('Job no longer matches the reviewed Sandbox apply')
        try:
            selections, _ = _read_selection(job, plan.sources, plan.files, plan.allow_overwrite)
        except (OSError, ValueError, PreviewError, RecursionError):
            return 'rejected', 'Sandbox apply rejected: bundle_sha256 could not be re-verified (missing or unsafe export).'
        actual = _bundle_digest(job, selections, plan.allow_overwrite)
        if not hmac.compare_digest(actual, plan.bundle_sha256):
            return 'rejected', 'Sandbox apply rejected: bundle_sha256 mismatch; no host files were changed.'
        _preflight(selections, plan.allow_overwrite)
    except SandboxApplyError as exc:
        return 'rejected', _redact(f'Sandbox apply rejected: {exc}. No host files were changed.')
    except (OSError, ValueError, PreviewError, sqlite3.Error, RecursionError):
        return 'rejected', 'Sandbox apply rejected: could not verify the job or host destinations. No files were changed.'

    # Reuse the verified in-memory payload, never reread the export after hashing.
    # All preflights above are read-only; this is not a cross-filesystem transaction.
    started = False
    sources = files = 0
    try:
        # Apply all Git patches before direct writes. A folder source nested in a
        # checkout can otherwise replace its attributes after git apply --check.
        for sel in selections:
            if sel.sections:
                with open_directory(sel.source.path, allow_dir_writes=True) as root, root.child('.git'):
                    _destinations(root, sel, plan.allow_overwrite)
                    started = True
                    _git(root.path, 'apply', '--whitespace=nowarn', '-', patch=sel.patch)
        for sel in selections:
            if not (sel.sections or sel.writes or sel.deletes):
                continue
            with open_directory(sel.source.path, allow_dir_writes=True) as root:
                for path, data in sel.writes.items():
                    started = True
                    _write(root, path, data, overwrite=sel.source.kind == 'folder' or plan.allow_overwrite)
                for path in sel.deletes:
                    started = True
                    _delete(root, path)
            sources += 1
            files += sum(len(section.files) for section in sel.sections) + len(sel.writes) + len(sel.deletes)
    except Exception:  # noqa: BLE001 - any failure after writes start makes the outcome uncertain.
        if started:
            return 'outcome_unknown', 'Sandbox apply stopped unexpectedly. Inspect the host trees for partial changes.'
        return 'rejected', 'Sandbox apply rejected: host destination no longer safe. No files were changed.'
    return 'applied', f'Applied Sandbox changes to {files} file(s) across {sources} source(s). Nothing was committed.'
