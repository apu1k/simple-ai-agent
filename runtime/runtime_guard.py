"""Prevent ordinary development tools from modifying the live installation.

This is a path check, not an OS sandbox. Check again at execution because the
filesystem may have changed since proposal (including while a chat was closed).
"""

import os
from pathlib import Path, PurePath


class RuntimeWriteError(ValueError):
    """An ordinary development write would affect the live installation."""


def _overlaps(target: PurePath, root: PurePath, *, include_ancestors: bool) -> bool:
    # PureWindowsPath compares case-insensitively, including on non-Windows hosts.
    return target.is_relative_to(root) or (include_ancestors and root.is_relative_to(target))


def require_runtime_write(
    target: Path, installation_root: Path | None, *, include_ancestors: bool = False,
) -> None:
    """Reject writes inside the installation, and optionally operations enclosing it."""
    if installation_root is None:
        return
    try:
        # Keep the lexical name even if one of its components points *out* of
        # the installation. Resolve the original spelling, not the normalized
        # one: '..' after a symlink need not mean its lexical parent.
        lexical_target = Path(os.path.abspath(target))
        lexical_root = Path(os.path.abspath(installation_root))
        roots = (lexical_root, installation_root.resolve())
        targets = (lexical_target, target.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeWriteError(f"Cannot verify live runtime write protection for {target}: {exc}") from exc
    if any(_overlaps(path, root, include_ancestors=include_ancestors) for path in targets for root in roots):
        raise RuntimeWriteError(
            f"Live runtime is protected: cannot modify {target} (installation: {installation_root}). "
            "Use an isolated development workspace."
        )
