"""Resolve local Git checkout metadata without Git discovery or link traversal."""

from __future__ import annotations

import os
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from night_shifts.gate_b_files import Directory, _extended, open_directory
from night_shifts.gate_b_profile import OID, PreviewError, portable

_MAX_METADATA_BYTES = 16 * 1024


@dataclass(frozen=True)
class GitCheckout:
    work_tree: Path
    git_dir: Path
    common_dir: Path
    is_linked_worktree: bool

    def git_args(self) -> tuple[str, str]:
        return f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}"


def _entry(directory: Directory, name: str) -> os.stat_result | None:
    path = name if directory.posix_fd is not None else _extended(directory.path / name)
    try:
        info = os.stat(path, dir_fd=directory.posix_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise PreviewError(f"Git metadata must not be a symlink or reparse point: {str(directory.path / name)!r}")
    return info


def _line(stack: ExitStack, directory: Directory, name: str) -> str:
    info = _entry(directory, name)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise PreviewError(f"expected a regular Git metadata file: {name}")
    stream = stack.enter_context(directory.file(name))
    data = stream.read(_MAX_METADATA_BYTES + 1)
    if len(data) > _MAX_METADATA_BYTES:
        raise PreviewError(f"oversized Git metadata file: {name}")
    if data.endswith(b"\n"):
        data = data[:-1].removesuffix(b"\r")
    try:
        line = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PreviewError(f"Git metadata file must be UTF-8: {name}") from exc
    if not line or any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in line):
        raise PreviewError(f"expected a single line in Git metadata file: {name}")
    return line


def _pointer_path(base: Path, value: str) -> Path:
    if not value or value != value.strip():
        raise PreviewError("expected a nonempty path with no surrounding whitespace in Git metadata")
    path = Path(value)
    if path.anchor and not path.is_absolute():
        raise PreviewError("Git metadata path must be absolute or relative to its containing directory")
    current = Path(path.anchor) if path.is_absolute() else base
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        if part == "..":
            if current == current.parent:
                raise PreviewError("Git metadata path traverses above the filesystem root")
            # Do not normalize away 'link/..' (or a nonexistent component).
            with open_directory(current):
                current = current.parent
        else:
            if os.name == "nt" and part.casefold() != ".git":
                portable((part,))  # No device names, ADS, or trailing-dot/space aliases.
            current /= part
    return current


def _valid_head(head: str) -> bool:
    if OID.fullmatch(head):
        return True
    if not head.startswith("ref: refs/"):
        return False
    ref = head.removeprefix("ref: ")
    return (not any(char in " ~^:?*[\\" for char in ref)
            and ".." not in ref and "@{" not in ref and not ref.endswith(".")
            and all(part and not part.startswith(".") and not part.endswith(".lock") for part in ref.split("/")))


def _outside_worktree(metadata: Directory, root: Directory) -> None:
    # A linked checkout's metadata must not be addressable by an otherwise
    # ordinary workspace file path. Use filesystem identity for case/alias handling.
    root_info = os.fstat(root.posix_fd) if root.posix_fd is not None else os.stat(_extended(root.path))
    for path in (metadata.path, *metadata.path.parents):
        name = path if root.posix_fd is not None else _extended(path)
        if os.path.samestat(os.stat(name, follow_symlinks=False), root_info):
            raise PreviewError("linked worktree Git metadata must be outside the checkout")


def _resolve(stack: ExitStack, root: Directory) -> GitCheckout:
    info = _entry(root, ".git")
    if info is None:
        raise PreviewError("missing .git entry")
    if stat.S_ISDIR(info.st_mode):
        git = stack.enter_context(root.child(".git"))
        if _entry(git, "commondir") is not None:
            raise PreviewError("unexpected commondir in a standard Git checkout")
        return GitCheckout(root.path, git.path, git.path, False)
    if not stat.S_ISREG(info.st_mode):
        raise PreviewError(".git must be a directory or a regular gitdir pointer file")

    prefix = "gitdir: "
    pointer = _line(stack, root, ".git")
    if not pointer.startswith(prefix):
        raise PreviewError("expected 'gitdir: <path>' in .git")
    path = _pointer_path(root.path, pointer[len(prefix):])
    git = stack.enter_context(open_directory(path))
    _outside_worktree(git, root)
    head = _line(stack, git, "HEAD")
    if not _valid_head(head):
        raise PreviewError("invalid linked worktree HEAD")
    common_path = _pointer_path(git.path, _line(stack, git, "commondir"))
    common = stack.enter_context(open_directory(common_path))
    if common.path.samefile(git.path):
        raise PreviewError("linked worktree commondir must be distinct from its gitdir")
    _outside_worktree(common, root)
    stack.enter_context(common.child("objects"))
    stack.enter_context(common.child("refs"))
    if _entry(git, "gitdir") is not None:
        back_pointer = _pointer_path(git.path, _line(stack, git, "gitdir"))
        if back_pointer != root.path / ".git":
            raise PreviewError("linked worktree gitdir back-pointer does not identify this checkout's .git")
    return GitCheckout(root.path, git.path, common.path, True)


@contextmanager
def resolve_git_checkout(root: Directory, *, error: type[Exception] = PreviewError) -> Iterator[GitCheckout]:
    """Validate a pinned checkout root and keep its no-follow metadata handles open.

    Paths are local to an operator-owned repository, including its config and
    object store. Callers must pass the resolved git-dir, work-tree and common
    directory explicitly to Git rather than letting it reread the pointers.
    """
    with ExitStack() as stack:
        try:
            checkout = _resolve(stack, root)
        except (OSError, PreviewError, ValueError) as exc:
            raise error(f"Unsafe Git checkout {str(root.path)!r}: {exc}") from exc
        yield checkout
