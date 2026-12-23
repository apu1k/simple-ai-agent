"""Cache small Git starter repos; tests only ever mutate their own copies."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE_IDENTITY = ("Fixture", "fixture@example.invalid")


def template_git(repo: Path, *args: str) -> bytes:
    # A template must not depend on which test's environment first builds it.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    return subprocess.run(
        ["git", "-C", str(repo), "-c", f"core.attributesFile={os.devnull}", *args],
        check=True, capture_output=True, timeout=20, env=env,
    ).stdout


def git_commit_fast(repo, message, *, identity=FIXTURE_IDENTITY, run_git=template_git, allow_empty=False):
    """Commit the staged changes without writes to the repository's config."""
    name, email = identity
    empty_args = ("--allow-empty",) if allow_empty else ()
    run_git(repo, "-c", f"user.name={name}", "-c", f"user.email={email}",
            "-c", "commit.gpgSign=false", "commit", *empty_args, "-m", message)


def init_repo(repo, files=None, *, branch="main", message="Base", autocrlf=False,
              force_add=False, identity=FIXTURE_IDENTITY):
    """Build a standalone, single-commit template from exact working-tree bytes."""
    repo.mkdir()
    branch_args = ("-b", branch) if branch is not None else ()
    template_git(repo, "init", "--template=", *branch_args)
    if autocrlf is not None:
        template_git(repo, "config", "core.autocrlf", "true" if autocrlf else "false")
    if files:
        for name, content in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        add_args = ("-f",) if force_add else ()
        template_git(repo, "add", *add_args, ".")
    git_commit_fast(repo, message, identity=identity, allow_empty=not files)
    return template_git(repo, "rev-parse", "HEAD").decode().strip()


def repoint_origin(repo: Path, origin: Path) -> None:
    """Update the URL Git wrote with clone/remote add, leaving other config intact."""
    config = repo / ".git" / "config"
    url = origin.absolute().as_posix()
    for char, escape in [("\\", r"\\"), ('"', r'\"'), ("\n", r"\n"), ("\t", r"\t"), ("\b", r"\b")]:
        url = url.replace(char, escape)
    value = f'"{url}"'.encode()
    text, count = re.subn(
        rb'^(\[remote "origin"\]\r?\n[ \t]+url[ \t]*=[ \t]*)[^\r\n]*',
        lambda match: match[1] + value, config.read_bytes(), flags=re.MULTILINE,
    )
    assert count == 1, f"Expected one Git-generated origin URL in {config}"
    config.write_bytes(text)


class GitTemplates:
    def __init__(self, root: Path):
        self._root = root
        self._templates = {}

    def copy(self, build, /, *args, **destinations):
        """Run build(root, *args) once, then copy its named repos and return its metadata.

        Builders create standalone or bare repos under root and return immutable
        metadata (e.g. commit IDs). Create linked worktrees *after* copying.
        """
        key = (build, args)
        if key not in self._templates:
            root = self._root / str(len(self._templates))
            root.mkdir()
            try:
                metadata = build(root, *args)
            except Exception:
                shutil.rmtree(root)
                raise
            self._templates[key] = root, metadata
        root, metadata = self._templates[key]
        for name, destination in destinations.items():
            source = root / name
            dot_git = source / ".git"
            git_dir = dot_git if dot_git.is_dir() else source
            if (dot_git.is_file() or (git_dir / "worktrees").exists()
                    or (git_dir / "objects" / "info" / "alternates").exists()):
                raise ValueError(f"Cannot copy Git template with external paths: {source}")
            shutil.copytree(source, destination, symlinks=True)
        return metadata


@pytest.fixture(scope="session")
def git_templates(tmp_path_factory):
    # xdist gives each worker its own base temp directory and session fixture.
    return GitTemplates(tmp_path_factory.mktemp(f"git-templates-{os.getpid()}"))
