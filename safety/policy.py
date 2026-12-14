"""Deterministic risk checks for edits after the user opts into Auto-Apply."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from night_shifts.gate_b_profile import collisions_key, matches
from safety.config import AutoApplyConfig


def _protected(relative: Path, globs: Sequence[str]) -> bool:
    parts = tuple(collisions_key(part) for part in relative.parts)
    if not parts or any(
        part == ".git"
        or part.startswith(".env")
        or part.endswith((".", " "))
        or ":" in part
        for part in parts
    ):
        return True
    return any(
        matches(collisions_key(pattern.replace("\\", "/")), parts) for pattern in globs
    )


def _path_denial(
    path: Path | str, repo_root: Path | None, globs: Sequence[str]
) -> str | None:
    if repo_root is None:
        return "missing repository root"
    try:
        root = repo_root.resolve(strict=True)
        if not root.is_dir():
            return "invalid repository root"
        # Check both the name being replaced and its destination. A symlink
        # must not hide a protected target or make a protected name editable.
        base = Path(os.path.abspath(repo_root))
        # On POSIX a backslash can also be a literal filename character.
        # Neither interpretation may lead outside the repo or into a deny rule.
        for name in {Path(path), Path(str(path).replace("\\", "/"))}:
            target = repo_root / name
            resolved = target.resolve()
            if not resolved.is_relative_to(root):
                return "target outside repository root"
            lexical = Path(os.path.abspath(target))
            relative = lexical.relative_to(
                base if lexical.is_relative_to(base) else root
            )
            if _protected(relative, globs) or _protected(
                resolved.relative_to(root), globs
            ):
                return "protected path"
    except (OSError, RuntimeError, ValueError):
        return "cannot safely resolve target path"
    return None


def is_protected_path(
    path: Path | str,
    repo_root: Path | None,
    protected_globs: Sequence[str],
) -> bool:
    return _path_denial(path, repo_root, protected_globs) is not None


def can_auto_apply(
    *,
    operation: str,
    target_path: Path | str,
    repo_root: Path | None,
    config: AutoApplyConfig,
    watcher_halted: bool = False,
) -> tuple[bool, str]:
    if watcher_halted:
        return False, "watcher halted"
    if operation not in config.allowed_operations:
        return False, "operation not allowed"
    reason = _path_denial(target_path, repo_root, config.protected_path_globs)
    if reason is not None:
        return False, reason
    return True, "allowed"
