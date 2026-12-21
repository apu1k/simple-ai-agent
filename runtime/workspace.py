"""Resolve chat locations without changing the process cwd or live runtime roots."""

from pathlib import Path


def workspace_for(directory: Path, current_root: Path | None = None) -> Path:
    """Keep a containing workspace unless we enter a nested Git checkout."""
    boundary = current_root if current_root is not None and directory.is_relative_to(current_root) else None
    for parent in (directory, *directory.parents):
        if parent == boundary:
            return parent
        # A .git directory or worktree/submodule pointer is a navigation hint,
        # not authorization to operate on Git metadata.
        marker = parent / ".git"
        try:
            if marker.is_dir() or marker.is_file():
                return parent
        except OSError:
            pass
    return directory


def saved_path(value: object) -> Path | None:
    """Older history may have no path, or a path from another platform."""
    if isinstance(value, str) and Path(value).is_absolute():
        return Path(value)
    return None


def existing_directory(path: Path | None) -> Path | None:
    if path is not None:
        try:
            resolved = path.resolve(strict=True)
            if resolved.is_dir():
                return resolved
        except (OSError, RuntimeError, ValueError):
            pass
    return None
