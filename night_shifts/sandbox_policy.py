"""Deterministic write-scope and review checks, not a guest security boundary."""

from __future__ import annotations

import ast
import io
import re
import textwrap
import tokenize
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from night_shifts.gate_b_profile import (
    MAX_DEPTH,
    PreviewError,
    Source,
    collisions_key,
    matches,
    portable,
)

MAX_WRITE_GLOBS = 64
MAX_INSPECT_PATCH_BYTES = 256 * 1024
_MAX_INSPECT_PATHS = 2048
_MAX_FINDINGS = 32


def _globs(value: object) -> tuple[str, ...]:
    if not isinstance(value, (tuple, list)) or len(value) > MAX_WRITE_GLOBS:
        raise ValueError(f'write globs must be a list or tuple of up to {MAX_WRITE_GLOBS} patterns')
    result = []
    for pattern in value:
        if not isinstance(pattern, str) or not 1 <= len(pattern) <= 256 or pattern.startswith('!'):
            raise ValueError('write globs must be nonempty relative patterns of at most 256 characters')
        parts = pattern.split('/')
        if (len(parts) > MAX_DEPTH
                or any(part.casefold() in ('', '.', '..', '.git') or ('**' in part and part != '**') for part in parts)
                or any(ch in '\\<>:"|' or unicodedata.category(ch) in ('Cc', 'Cf', 'Cs') for ch in pattern)):
            raise ValueError('invalid write glob: use portable slash-separated patterns')
        # Reject unterminated character classes rather than silently treating them as literals.
        # As in fnmatch, an initial ] inside a class is literal (e.g. []a]).
        for part in parts:
            i = 0
            while (i := part.find('[', i)) != -1:
                i += 1
                if part[i:i + 1] == '!':
                    i += 1
                if part[i:i + 1] == ']':
                    i += 1
                i = part.find(']', i)
                if i == -1:
                    raise ValueError('unterminated character class in write glob')
                i += 1
        result.append(pattern)
    return tuple(result)


@dataclass(frozen=True)
class SandboxPolicy:
    allowed_write_globs: tuple[str, ...] = ()
    denied_write_globs: tuple[str, ...] = ()
    max_repeated_failures: int = 4
    max_same_file_edits: int = 20
    max_total_tokens: int = 0
    max_cost_usd: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, 'allowed_write_globs', _globs(self.allowed_write_globs))
        object.__setattr__(self, 'denied_write_globs', _globs(self.denied_write_globs))
        for name, low, high in (('max_repeated_failures', 1, 500), ('max_same_file_edits', 1, 500),
                                ('max_total_tokens', 0, 10**9)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'{name} must be an integer from {low} to {high}')
        if type(self.max_cost_usd) not in (int, float) or not 0.0 <= self.max_cost_usd <= 1000.0:
            raise ValueError('max_cost_usd must be a number from 0.0 to 1000.0')


def validate_sandbox_policy(raw: object) -> SandboxPolicy:
    """Validate a policy instance or its JSON object; missing fields use defaults."""
    if isinstance(raw, SandboxPolicy):
        return raw
    if not isinstance(raw, dict) or raw.keys() - SandboxPolicy.__dataclass_fields__.keys():
        raise ValueError('invalid sandbox policy object or unknown fields')
    return SandboxPolicy(**raw)


def write_scope_violation(policy: SandboxPolicy, path: str) -> str | None:
    """Check a source-relative POSIX path, without normalizing away unsafe components."""
    if len(path) > 1024:
        return 'invalid portable write path'
    parts = tuple(path.split('/'))
    if any(part.casefold() == '.git' for part in parts):
        return 'invalid portable write path'
    try:
        portable(parts)
    except PreviewError:
        return 'invalid portable write path'
    if any(matches(pattern, parts) for pattern in policy.denied_write_globs):
        return 'path matched denied_write_globs'
    if policy.allowed_write_globs and not any(matches(pattern, parts) for pattern in policy.allowed_write_globs):
        return 'path is outside allowed_write_globs'
    return None


def _literal_prefix(pattern: str) -> tuple[str, ...]:
    result = []
    for part in PurePosixPath(pattern).parts:
        if any(ch in part for ch in '*?['):
            break
        result.append(collisions_key(part))
    return tuple(result)


def _prefixes_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    common = min(len(a), len(b))
    return a[:common] == b[:common]


def policies_may_overlap(
    policy_a: SandboxPolicy, sources_a: Iterable[Source], policy_b: SandboxPolicy, sources_b: Iterable[Source],
) -> bool:
    """Prove disjointness only from different roots or diverging literal path components.

    Deny rules never prove disjointness. For nested roots we do not try to
    translate one job's globs into the other's namespace.
    """
    def roots(sources: Iterable[Source]) -> set[tuple[str, ...]]:
        return {tuple(collisions_key(part) for part in source.path.resolve().parts)
                for source in sources if source.access == 'writable'}

    try:
        a_roots, b_roots = roots(sources_a), roots(sources_b)
    except (OSError, RuntimeError, ValueError):
        return True  # Cannot prove that the host roots are distinct.
    shared = False
    for a in a_roots:
        for b in b_roots:
            if a == b:
                shared = True
            elif _prefixes_overlap(a, b):
                return True
    if not shared:
        return False
    a_prefixes = [_literal_prefix(p) for p in policy_a.allowed_write_globs] or [()]
    b_prefixes = [_literal_prefix(p) for p in policy_b.allowed_write_globs] or [()]
    return any(_prefixes_overlap(a, b) for a in a_prefixes for b in b_prefixes)


# Git's C-quoted paths use octal *bytes*, not Unicode escapes. Never pass a
# guest-controlled patch to Git or decode it as a Python literal.
_QUOTED_PATH = re.compile(r'"(?:[^"\\\n]|\\(?:[0-3][0-7]{2}|["\\abfnrtv]))*"')
_ESCAPED = dict(zip('"\\abfnrtv', b'"\\\a\b\f\n\r\t\v', strict=True))
_HUNK = re.compile(r'^@@ -[0-9]{1,12}(?:,([0-9]{1,12}))? \+[0-9]{1,12}(?:,([0-9]{1,12}))? @@(?: |$)')
_MODE = re.compile(r'^(old mode|new mode|new file mode|deleted file mode) ([0-7]{6})$')
_SKIP_MARKS = {'pytest.mark.skip', 'pytest.mark.skipif', 'pytest.mark.xfail'}
_SKIP_CALLS = {'pytest.skip', 'pytest.xfail'}


def _patch_path(raw: str, prefix: str = '') -> str:
    if raw == '/dev/null':
        return ''
    if raw.startswith('"'):
        if _QUOTED_PATH.fullmatch(raw) is None:
            raise ValueError('invalid quoted path')
        value = raw[1:-1].encode('utf-8')
        value = re.sub(rb'\\([0-3][0-7]{2}|["\\abfnrtv])',
                       lambda m: bytes([int(m[1], 8) if len(m[1]) == 3 else _ESCAPED[m[1].decode('ascii')]]), value)
        raw = value.decode('utf-8')
    if not raw.startswith(prefix) or len(raw) <= len(prefix):
        raise ValueError('invalid diff path')
    return raw[len(prefix):]


def _git_paths(raw: str) -> tuple[str, str] | None:
    if raw.startswith('"'):
        first = _QUOTED_PATH.match(raw)
        if first is None or raw[first.end():first.end() + 1] != ' ':
            return None
        return _patch_path(first[0], 'a/'), _patch_path(raw[first.end() + 1:], 'b/')
    # Unquoted names may contain spaces (including " b/"). Prefer a unique
    # split, or the midpoint when both sides are exactly the same name.
    middle = (len(raw) - 1) // 2
    if raw.startswith('a/') and raw[middle:middle + 3] == ' b/' and raw[2:middle] == raw[middle + 3:]:
        return raw[2:middle], raw[middle + 3:]
    candidates = [m.start() for m in re.finditer(r' (?=b/|"b/)', raw)]
    if len(candidates) != 1:
        return None
    index = candidates[0]
    return _patch_path(raw[:index], 'a/'), _patch_path(raw[index + 1:], 'b/')


def _dotted(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return '.'.join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ''


def _risky(name: str) -> bool:
    return (name in {'eval', 'exec', '__import__', 'builtins.eval', 'builtins.exec', 'builtins.__import__',
                     'os.system', 'subprocess', 'socket', 'urllib', 'http.client'}
            or name.startswith(('subprocess.', 'socket.', 'urllib.', 'http.client.')))


def _ast_signals(tree: ast.AST, test: bool) -> Counter[str]:
    counts: Counter[str] = Counter()
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update({name.asname: name.name for name in node.names if name.asname})
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            aliases.update({name.asname or name.name: f'{node.module}.{name.name}' for name in node.names})

    def qualified(node: ast.AST) -> str:
        path = _dotted(node)
        root, dot, rest = path.partition('.')
        return aliases.get(root, root) + dot + rest

    for node in ast.walk(tree):
        if test and isinstance(node, (ast.Attribute, ast.Name)) and (name := qualified(node)) in _SKIP_MARKS:
            counts[name] += 1  # Includes decorators, pytestmark and parameter-level marks.
        elif isinstance(node, ast.Call):
            name = qualified(node.func)
            flagged = name in _SKIP_CALLS if test else _risky(name)
            if flagged:
                counts[name] += 1
        elif test and isinstance(node, ast.Assert):
            counts['assert'] += 1
        elif test and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith('test_'):
            counts['test_function'] += 1
        elif not test and isinstance(node, ast.Import):
            for target in node.names:
                if _risky(target.name):
                    counts[target.name] += 1
        elif not test and isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for target in node.names:
                name = f'{node.module}.{target.name}'
                if _risky(name):
                    counts[name] += 1
    return counts


def _token_signals(snippet: str, test: bool) -> Counter[str]:
    # A hunk may start inside a block or end mid-statement. Use tokens, not
    # substring search; comments and string literals are never names here.
    tokens: list[tuple[int, str]] = []
    try:
        lines = (line.lstrip(' \t') for line in io.StringIO(snippet))
        for token in tokenize.generate_tokens(lambda: next(lines, '')):
            if token.type not in (tokenize.INDENT, tokenize.DEDENT, tokenize.NL, tokenize.COMMENT):
                tokens.append((token.type, token.string))
    except (SyntaxError, tokenize.TokenError):
        pass  # Keep complete tokens emitted before the incomplete statement.
    counts: Counter[str] = Counter()
    i = 0
    while i < len(tokens):
        kind, value = tokens[i]
        previous = tokens[i - 1][1] if i else ''
        i += 1
        if kind != tokenize.NAME:
            continue
        if value in ('import', 'from') and previous != 'from':
            start = i - 1
            while i < len(tokens) and tokens[i][0] not in (tokenize.NEWLINE, tokenize.ENDMARKER) and tokens[i][1] != ';':
                i += 1
            try:
                statement = tokenize.untokenize(tokens[start:i]).strip()
                counts.update(_ast_signals(ast.parse(statement), test))
            except (SyntaxError, ValueError, RecursionError):
                pass
            continue
        if test and value == 'assert':
            counts['assert'] += 1
        if test and value == 'def' and i < len(tokens) and tokens[i][1].startswith('test_'):
            counts['test_function'] += 1
        if previous == '.':
            continue
        names = [value]
        while i + 1 < len(tokens) and tokens[i][1] == '.' and tokens[i + 1][0] == tokenize.NAME:
            names.append(tokens[i + 1][1])
            i += 2
        name = '.'.join(names)
        call = i < len(tokens) and tokens[i][1] == '(' and previous != 'def'
        skip = name in _SKIP_MARKS or (call and name in _SKIP_CALLS)
        flagged = skip if test else call and _risky(name)
        if flagged:
            counts[name] += 1
    return counts


def _signals(lines: list[str], test: bool) -> Counter[str]:
    snippet = textwrap.dedent('\n'.join(lines))
    try:
        return _ast_signals(ast.parse(snippet), test)
    except (SyntaxError, ValueError, RecursionError):
        return _token_signals(snippet, test)


@dataclass
class _FileDiff:
    header: tuple[str, str] | None = None
    old_path: str | None = None
    new_path: str | None = None
    modes: dict[str, str] = field(default_factory=dict)
    binary: bool = False
    hunks: list[tuple[list[str], list[str], list[str]]] = field(default_factory=list)


def _inspect_patch(patch: str, report: _ReviewInspector) -> None:
    file: _FileDiff | None = None
    before: list[str] = []
    after: list[str] = []
    added: list[str] = []
    old_left = new_left = 0
    git_diff = False
    hunk_valid = False
    for line in patch.split('\n'):
        if line.startswith('diff --git '):
            if file is not None:
                report.file(file)
            if old_left or new_left:
                report.incomplete = True
            old_left = new_left = 0
            file = _FileDiff()
            git_diff = True
            try:
                file.header = _git_paths(line[len('diff --git '):])
            except ValueError:
                report.incomplete = True
            continue
        if old_left or new_left:
            marker = line[:1]
            if marker == '\\':  # "No newline at end of file"
                continue
            if marker in (' ', '-') and old_left:
                before.append(line[1:])
                old_left -= 1
            elif marker != '+':
                hunk_valid = False
            if marker in (' ', '+') and new_left:
                after.append(line[1:])
                if marker == '+':
                    added.append(line[1:])
                new_left -= 1
            elif marker != '-':
                hunk_valid = False
            if not hunk_valid:
                report.incomplete = True
            elif old_left == new_left == 0 and file is not None:
                file.hunks.append((before, after, added))
            continue
        if line.startswith('--- ') and (file is None or (not git_diff and file.new_path is not None)):
            if file is not None:
                report.file(file)
            file = _FileDiff()
        if file is None:
            if line.strip():
                report.incomplete = True
            continue
        try:
            if line.startswith(('--- ', '+++ ')):
                old = line.startswith('--- ')
                label = line[4:].split('\t', 1)[0]
                prefix = ('a/' if old else 'b/') if git_diff or label.startswith(('a/', 'b/')) else ''
                path = _patch_path(label, prefix)
                if old:
                    file.old_path = path
                else:
                    file.new_path = path
            elif line.startswith(('rename from ', 'rename to ', 'copy from ', 'copy to ')):
                _, direction, raw = line.split(' ', 2)
                if direction == 'from':
                    file.old_path = _patch_path(raw)
                else:
                    file.new_path = _patch_path(raw)
            elif line == 'GIT binary patch' or (line.startswith('Binary files ') and line.endswith(' differ')):
                file.binary = True
            elif mode := _MODE.fullmatch(line):
                file.modes[mode[1]] = mode[2]
            elif line.startswith('index ') and line.endswith(' 120000'):
                file.modes['index'] = '120000'
            elif hunk := _HUNK.match(line):
                old_left = int(hunk[1] or '1')
                new_left = int(hunk[2] or '1')
                before, after, added = [], [], []
                hunk_valid = True
            elif line.startswith('@@'):
                report.incomplete = True
        except ValueError:
            report.incomplete = True
    if old_left or new_left:
        report.incomplete = True
    if file is not None:
        report.file(file)


def _is_test_path(path: str) -> bool:
    relative = PurePosixPath(path)
    return (bool(relative.parts) and relative.parts[0] == 'tests') or (
        relative.suffix == '.py' and (relative.name.startswith('test_') or relative.name.endswith('_test.py'))
    )


class _ReviewInspector:
    def __init__(self, policy: SandboxPolicy) -> None:
        self.policy = policy
        self.unrestricted = SandboxPolicy()
        self.incomplete = False
        self.findings: list[dict[str, str]] = []
        self.seen: set[tuple[str, str]] = set()
        self.source = ''

    def add(self, severity: str, code: str, path: str, detail: str) -> None:
        key = (code, path)
        if key in self.seen:
            return
        # Reserve the final slot to explicitly report incomplete inspection.
        if len(self.findings) >= _MAX_FINDINGS - 1 and code != 'inspection_incomplete':
            self.incomplete = True
            return
        self.seen.add(key)
        finding = {'severity': severity, 'code': code, 'path': path, 'detail': detail}
        if self.source:
            finding['source'] = self.source
        self.findings.append(finding)

    def path(self, path: str) -> None:
        if reason := write_scope_violation(self.policy, path):
            safe_path = path if reason != 'invalid portable write path' else ''
            self.add('high', 'out_of_scope_write', safe_path, reason)

    def file(self, diff: _FileDiff) -> None:
        fallback = diff.header or ('', '')
        old = diff.old_path if diff.old_path is not None else fallback[0]
        new = diff.new_path if diff.new_path is not None else fallback[1]
        for name in sorted({old, new, *fallback} - {''}):
            self.path(name)
        path = new or old
        if not path:
            self.incomplete = True
        if not path or write_scope_violation(self.unrestricted, path):
            path = ''  # Never echo malformed/control-bearing names in findings.
        if diff.binary:
            self.add('high', 'binary_patch', path, 'Binary Git patch.')
        if '120000' in diff.modes.values():
            self.add('high', 'symlink_mode', path, 'Git patch contains symlink mode 120000.')
        if any(diff.modes.get(key) == '100755' for key in ('new mode', 'new file mode')):
            self.add('high', 'executable_mode', path, 'Git patch introduces executable mode 100755.')
        test = bool(path) and (_is_test_path(old) or _is_test_path(new))
        if not test and PurePosixPath(path).suffix != '.py':
            return
        before: Counter[str] = Counter()
        after: Counter[str] = Counter()
        adds_assert = False
        for old_lines, new_lines, added_lines in diff.hunks:
            before.update(_signals(old_lines, test))
            after.update(_signals(new_lines, test))
            if test and not adds_assert:
                adds_assert = bool(_signals(added_lines, True)['assert'])
        if test:
            if any(after[name] > before[name] for name in _SKIP_MARKS | _SKIP_CALLS):
                self.add('medium', 'test_skip_added', path, 'Added pytest skip or xfail.')
            if before['test_function'] > after['test_function']:
                self.add('medium', 'test_function_removed', path, 'Net deletion of test functions.')
            if before['assert'] > after['assert'] and not adds_assert:
                self.add('medium', 'test_assert_removed', path, 'Removed assertions without adding any.')
        elif added := sorted(after - before):
            self.add('medium', 'risky_runtime_primitive', path, 'Added runtime primitives: ' + ', '.join(added)[:160])


def inspect_review_changes(changes: Mapping[str, Any], policy: SandboxPolicy | None = None) -> dict[str, Any]:
    """Inspect bounded Git patch text and relative path lists, without reading files.

    Accept a source record (``patch`` plus exported path lists), or a bundle
    with ``sources``. Findings are advisory; a bounded diff is not a full AST
    or a proof of what ran in the VM.
    """
    report = _ReviewInspector(policy or SandboxPolicy())
    patch_budget, path_budget = MAX_INSPECT_PATCH_BYTES, _MAX_INSPECT_PATHS
    sources = changes.get('sources', [changes])
    if not isinstance(sources, (list, tuple)):
        sources = []
        report.incomplete = True
    if len(sources) > 32:
        report.incomplete = True
    for item in sources[:32]:
        if not isinstance(item, Mapping):
            report.incomplete = True
            continue
        report.seen.clear()  # Do not deduplicate the same relative path across sources.
        source = item.get('source')
        report.source = source if isinstance(source, str) and re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', source) else ''
        patch = item.get('patch', item.get('patch_excerpt', ''))
        if isinstance(patch, str):
            encoded = patch[:patch_budget].encode('utf-8', errors='replace')
            truncated = len(patch) > patch_budget or len(encoded) > patch_budget or item.get('patch_truncated') is True
            data = encoded[:patch_budget]
            # Account for bytes, including multibyte strings cut at the budget.
            inspected = data.decode('utf-8', errors='ignore')
            patch_budget -= len(data)
            if truncated:
                report.incomplete = True
                inspected = inspected.rpartition('\n')[0] + '\n' if '\n' in inspected else ''
            _inspect_patch(inspected, report)
        else:
            report.incomplete = True
        for key in ('untracked_files', 'changed_files', 'deleted_files'):
            paths = item.get(key, [])
            if not isinstance(paths, (list, tuple)):
                report.incomplete = True
                continue
            if len(paths) > path_budget or item.get(key + '_truncated') is True:
                report.incomplete = True
            count = min(path_budget, len(paths))
            for path in paths[:count]:
                if isinstance(path, Mapping):
                    path = path.get('path')
                if isinstance(path, str):
                    report.path(path)
                else:
                    report.incomplete = True
            path_budget -= count
    if report.incomplete:
        report.source = ''
        report.add('medium', 'inspection_incomplete', '', 'Patch, path, or finding limit reached, or diff was not fully recognized.')
    return {'ok': not report.findings, 'warning_count': len(report.findings), 'findings': report.findings}
