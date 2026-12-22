"""Resolve the exclusion rules captured in a Sandbox repo profile."""

from __future__ import annotations

import os
from pathlib import Path

from night_shifts.gate_b_files import _extended, open_directory
from night_shifts.gate_b_profile import PreviewError, _patterns

DEFAULT_SENSITIVE_EXCLUDES: tuple[str, ...] = (
    ".env*", "**/.env*", "providers.toml", "**/providers.toml", "*.pem", "**/*.pem", "*.key", "**/*.key",
)
# Match directories at any depth. The scanner also applies directory rules to
# descendants, while allowing a later explicit ! rule to re-include a file.
DEFAULT_WORKING_TREE_EXCLUDES = DEFAULT_SENSITIVE_EXCLUDES + tuple(f"**/{name}" for name in (
    ".venv", "venv", ".agent_chat_history", ".agent_memory", ".agent_state", "logs", "__pycache__",
    ".pytest_cache", ".ruff_cache", ".mypy_cache", "*.db", "*.sqlite", "*.sqlite3", "*.sqlite-wal", "*.sqlite-shm",
))
_MAX_IGNORE_BYTES = 32 * 1024


class _DefaultExcludes:
    """Distinguish omission (enabled for repos) from an explicit repo-only argument."""


DEFAULT_EXCLUDES = _DefaultExcludes()


def load_sandboxignore(repo_root: Path) -> tuple[str, ...]:
    """Load ordered portable globs from the checkout, not from its Git revision."""
    name = ".sandboxignore"
    with open_directory(repo_root) as directory:
        try:
            if os.name == "nt":
                # The Windows safe opener wraps missing-file errors in PreviewError.
                # Check existence without following the leaf, then still open no-follow.
                os.lstat(_extended(directory.path / name))
            with directory.file(name) as stream:
                data = stream.read(_MAX_IGNORE_BYTES + 1)
        except FileNotFoundError:
            return ()
    if len(data) > _MAX_IGNORE_BYTES:
        raise PreviewError(".sandboxignore exceeds 32 KiB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PreviewError(".sandboxignore must be UTF-8") from exc
    rules = []
    for line in text.split("\n"):
        rule = line.strip()
        if rule and not rule.startswith("#"):
            rules.append(rule.removesuffix("/"))
    return _patterns(rules, allow_negation=True)


def resolve_repo_excludes(
    repo_root: Path, *, exclude: list[str] | None = None, include_default_excludes: bool = True,
) -> list[str]:
    if type(include_default_excludes) is not bool:
        raise ValueError("include_default_excludes must be a boolean")
    defaults = DEFAULT_SENSITIVE_EXCLUDES if include_default_excludes else ()
    explicit = () if exclude is None else _patterns(exclude, allow_negation=True)
    resolved = []
    seen: set[str] = set()
    for rule in (*defaults, *load_sandboxignore(repo_root), *explicit):
        if rule.startswith("!"):
            # A later positive duplicate may override this negation, including
            # when the negation uses a different glob with overlapping matches.
            seen.clear()
        elif rule in seen:
            continue
        else:
            seen.add(rule)
        resolved.append(rule)
    return list(_patterns(resolved, allow_negation=True))
