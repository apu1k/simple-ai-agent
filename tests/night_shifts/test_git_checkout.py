"""Unit tests for the no-follow Sandbox checkout resolver."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from night_shifts import git_checkout
from night_shifts.gate_b_files import open_directory
from night_shifts.gate_b_profile import PreviewError
from night_shifts.git_checkout import GitCheckout, resolve_git_checkout
from night_shifts.sandbox_merge import SandboxApplyError


@pytest.fixture
def layout(tmp_path):
    work = tmp_path / "linked"
    common = tmp_path / "main repo" / ".git"
    admin = common / "worktrees" / "linked"
    admin.mkdir(parents=True)
    work.mkdir()
    (common / "objects").mkdir()
    (common / "refs").mkdir()
    (work / ".git").write_bytes(f"gitdir: {os.path.relpath(admin, work)}\n".encode())
    (admin / "HEAD").write_bytes(b"ref: refs/heads/linked\n")
    (admin / "commondir").write_bytes(b"../..\n")
    (admin / "gitdir").write_bytes(f"{work / '.git'}\n".encode())
    return work, admin, common


@pytest.mark.parametrize("mode", ["relative", "absolute", "no-back-pointer"])
def test_resolves_linked_admin_layout(layout, mode):
    work, admin, common = layout
    if mode == "absolute":
        (work / ".git").write_bytes(f"gitdir: {admin}\r\n".encode())
        (admin / "commondir").write_bytes(str(common).encode())
        (admin / "gitdir").write_bytes(os.path.relpath(work / ".git", admin).encode())
        (admin / "HEAD").write_bytes(b"1" * 40)
    elif mode == "no-back-pointer":
        (admin / "gitdir").unlink()
    with open_directory(work) as root, resolve_git_checkout(root) as checkout:
        assert checkout == GitCheckout(work, admin, common, True)


def test_resolves_standard_checkout(layout):
    _, _, git_dir = layout
    with open_directory(git_dir.parent) as root, resolve_git_checkout(root) as checkout:
        assert checkout == GitCheckout(root.path, git_dir, git_dir, False)


@pytest.mark.parametrize("data", [b"gitdir:", b"gitdir:\tpath\n", b"GITDIR: path\n", b"gitdir:  \n",
                                  b"gitdir: x\nextra", b"gitdir: x\n\n", b"gitdir: x\0garbage",
                                  b"gitdir: \xff\n", b"gitdir: " + b"x" * (16 * 1024), b""])
def test_rejects_malformed_gitfile(layout, data):
    work, _, _ = layout
    (work / ".git").write_bytes(data)
    with open_directory(work) as root, pytest.raises(PreviewError, match="Unsafe Git checkout"), resolve_git_checkout(root):
        pytest.fail("accepted malformed .git pointer")


@pytest.mark.parametrize("bad", ["missing-gitdir", "not-directory", "not-worktree", "missing-commondir",
                                 "missing-common-directory", "non-git-common-directory", "missing-refs",
                                 "missing-head", "bad-head", "wrong-back-pointer"])
def test_rejects_untrusted_admin_layout(layout, tmp_path, bad):
    work, admin, common = layout
    other = tmp_path / "other"
    other.mkdir()
    if bad in {"missing-gitdir", "not-directory", "not-worktree"}:
        target = {"missing-gitdir": other / "inexistent", "not-directory": admin / "HEAD", "not-worktree": other}[bad]
        (work / ".git").write_bytes(f"gitdir: {target}\n".encode())
    elif bad == "missing-commondir":
        (admin / "commondir").unlink()
    elif bad in {"missing-common-directory", "non-git-common-directory"}:
        target = other / "inexistent" if bad == "missing-common-directory" else other
        (admin / "commondir").write_bytes(f"{target}\n".encode())
    elif bad == "missing-refs":
        (common / "refs").rmdir()
    elif bad == "missing-head":
        (admin / "HEAD").unlink()
    elif bad == "bad-head":
        (admin / "HEAD").write_bytes(b"ref: refs/heads/../../junk\n")
    else:
        (admin / "gitdir").write_bytes(f"{other / '.git'}\n".encode())
    with (open_directory(work) as root, pytest.raises(SandboxApplyError, match="Unsafe Git checkout"),
          resolve_git_checkout(root, error=SandboxApplyError)):
        pytest.fail("accepted invalid worktree metadata")


@pytest.mark.parametrize("embedded", ["gitdir", "common-dir"])
def test_rejects_metadata_inside_the_workspace(layout, embedded):
    work, admin, common = layout
    target = work / "ordinary workspace directory"
    if embedded == "gitdir":
        admin.rename(target)
        (work / ".git").write_bytes(f"gitdir: {target}\n".encode())
        (target / "commondir").write_bytes(f"{common}\n".encode())
    else:
        target.mkdir()
        (common / "objects").rename(target / "objects")
        (common / "refs").rename(target / "refs")
        (admin / "commondir").write_bytes(f"{target}\n".encode())
    with (open_directory(work) as root, pytest.raises(PreviewError, match="must be outside the checkout"),
          resolve_git_checkout(root)):
        pytest.fail("accepted Git metadata inside the workspace")


def _link(link, target, monkeypatch, *, directory):
    if os.name == "nt" and directory:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            # Without SeCreateSymbolicLinkPrivilege, exercise the same reparse
            # rejection using the attributes Windows reports for a file link.
            link.write_bytes(target.read_bytes())
            stat = os.stat

            def reparse(path, *args, **kwargs):
                info = stat(path, *args, **kwargs)
                if os.fspath(path) == git_checkout._extended(link) and kwargs.get("follow_symlinks") is False:
                    return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
                return info

            monkeypatch.setattr(git_checkout.os, "stat", reparse)


@pytest.mark.parametrize("where", ["gitfile", "standard-git-dir", "gitdir", "common-dir", "commondir-file", "dot-dot"])
def test_rejects_links_in_metadata_paths(layout, where, monkeypatch):
    work, admin, common = layout
    if where == "gitfile":
        link = work / ".git"
    elif where == "standard-git-dir":
        work = common.parent
        link = common
    elif where in {"gitdir", "dot-dot"}:
        link = admin
    elif where == "common-dir":
        # Link only the resolved common dir, not a gitdir ancestor.
        detached = work.parent / "separate admin"
        admin.rename(detached)
        (work / ".git").write_bytes(f"gitdir: {detached}\n".encode())
        (detached / "commondir").write_bytes(f"{common}\n".encode())
        link = common
    else:
        link = admin / "commondir"
    if where == "dot-dot":
        (work / ".git").write_bytes(f"gitdir: {admin}/../real-metadata\n".encode())
        target = admin.parent / "real-metadata"
    else:
        target = link.with_name("real-metadata")
    link.rename(target)
    _link(link, target, monkeypatch, directory=target.is_dir())
    with open_directory(work) as root, pytest.raises(PreviewError, match="Unsafe Git checkout"), resolve_git_checkout(root):
        pytest.fail("followed a Git metadata link")
