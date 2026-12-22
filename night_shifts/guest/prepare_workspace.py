#!/usr/bin/env python3
"""Guest boot helper: mount and verify the NSWORKSPACE input DVD and stage /workspace.

Standard-library-only so it runs directly on Ubuntu with ``/usr/bin/python3``.
Intended to run as systemd ``ExecStartPre=+`` (root) before the unprivileged
``worker_daemon.py`` starts as ``night-shift``:

1. Finds the optical device labeled ``NSWORKSPACE`` and mounts it read-only
   (``iso9660``, ``ro,nodev,nosuid,noexec``) at ``/mnt/input``.
2. Validates ``manifest.json``, ``sealed.json``, and every file's size & SHA-256
   on the mounted input media.
3. Exposes ``read-only`` sources at ``/workspace/<name>`` pointing to the
   read-only mount, and copies ``writable`` sources to ``/work/<name>`` (with
   exact POSIX modes, owned by ``night-shift``, and an initial local git commit
   for ``kind == "git"`` sources so ``git diff`` captures all edits).
4. Writes ``/run/night-shift/workspace_ready.json`` for ``worker_daemon.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

VOLUME_LABEL = "NSWORKSPACE"
_CHUNK_BYTES = 1024 * 1024
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_MODES = {"100644": 0o644, "100755": 0o755}


class WorkspacePrepError(RuntimeError):
    """Raised when input media mounting or manifest verification fails."""


def _canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _safe_rel_parts(rel_path: str) -> tuple[str, ...]:
    parts = tuple(rel_path.split("/"))
    if not parts or any(p in ("", ".", "..") or "\\" in p or "\x00" in p for p in parts):
        raise WorkspacePrepError(f"unsafe relative path in manifest: {rel_path!r}")
    return parts


def _verify_mount_read_only(mount_point: Path) -> bool:
    """Confirm the mountpoint is mounted read-only (Linux only)."""
    statvfs = getattr(os, "statvfs", None)
    st_rdonly = getattr(os, "ST_RDONLY", None)
    if statvfs is None or st_rdonly is None:
        return False
    flags = statvfs(str(mount_point)).f_flag
    if not (flags & st_rdonly):
        raise WorkspacePrepError(f"input mount {mount_point} is not mounted read-only")
    return True


def find_and_mount_input_dvd(mount_point: Path, *, wait_seconds: float = 10.0) -> str:
    """Locate the NSWORKSPACE optical device (waiting briefly for SCSI probe) and mount read-only."""
    deadline = time.monotonic() + wait_seconds
    devices: list[str] = []
    while True:
        blkid = subprocess.run(
            ["blkid", "-t", f"LABEL={VOLUME_LABEL}", "-o", "device"],
            capture_output=True,
            text=True,
            check=False,
        )
        devices = [line.strip() for line in blkid.stdout.splitlines() if line.strip()]
        if len(devices) == 1:
            break
        if len(devices) > 1 or time.monotonic() >= deadline:
            raise WorkspacePrepError(
                f"expected exactly 1 device labeled {VOLUME_LABEL}, found {devices!r}"
            )
        time.sleep(0.25)
    device = devices[0]
    mount_point.mkdir(parents=True, exist_ok=True)
    mount = subprocess.run(
        ["mount", "-t", "iso9660", "-o", "ro,nodev,nosuid,noexec", device, str(mount_point)],
        capture_output=True,
        text=True,
        check=False,
    )
    if mount.returncode != 0:
        raise WorkspacePrepError(
            f"failed to mount {device} at {mount_point}: {mount.stderr.strip()}"
        )
    _verify_mount_read_only(mount_point)
    return device


def verify_input_tree(input_root: Path) -> tuple[dict[str, Any], dict[str, str], int, int]:
    """Verify manifest.json, sealed.json, and every file/directory under input_root."""
    manifest_path = input_root / "manifest.json"
    seal_path = input_root / "sealed.json"
    workspace_dir = input_root / "workspace"
    if not manifest_path.is_file() or not seal_path.is_file() or not workspace_dir.is_dir():
        raise WorkspacePrepError("input root missing manifest.json, sealed.json, or workspace/")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkspacePrepError(f"invalid manifest or seal JSON: {exc}") from exc

    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise WorkspacePrepError("unsupported manifest version")
    if not isinstance(seal, dict):
        raise WorkspacePrepError("sealed.json must be an object")

    manifest_sha = _canonical_sha256(manifest)
    if seal.get("manifest_sha256") != manifest_sha:
        raise WorkspacePrepError("manifest.json digest does not match sealed.json")
    preview_sha = seal.get("preview_sha256")
    if not isinstance(preview_sha, str) or not _SHA_RE.fullmatch(preview_sha):
        raise WorkspacePrepError("sealed.json missing valid preview_sha256")

    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise WorkspacePrepError("manifest contains no sources")

    total_files = 0
    total_bytes = 0
    expected_source_names: set[str] = set()

    for source in sources:
        if not isinstance(source, dict):
            raise WorkspacePrepError("manifest source must be an object")
        name = source.get("name")
        kind = source.get("kind")
        access = source.get("access")
        entries = source.get("entries")
        if (
            not isinstance(name, str)
            or not _NAME_RE.fullmatch(name)
            or name in expected_source_names
            or kind not in ("git", "folder")
            or access not in ("read-only", "writable")
            or not isinstance(entries, list)
        ):
            raise WorkspacePrepError(f"invalid manifest source definition: {name!r}")
        expected_source_names.add(name)

        src_root = workspace_dir / name
        if not src_root.is_dir() or src_root.is_symlink():
            raise WorkspacePrepError(f"missing source directory on input media: {name!r}")

        expected_files: dict[str, dict[str, Any]] = {}
        expected_dirs: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise WorkspacePrepError("invalid manifest entry")
            parts = _safe_rel_parts(entry["path"])
            rel = "/".join(parts)
            for i in range(1, len(parts)):
                expected_dirs.add("/".join(parts[:i]))
            if entry.get("kind") == "directory":
                expected_dirs.add(rel)
            elif entry.get("kind") == "file":
                if entry.get("mode") not in _MODES or not _SHA_RE.fullmatch(str(entry.get("sha256", ""))):
                    raise WorkspacePrepError(f"invalid file entry metadata: {rel!r}")
                expected_files[rel] = entry
            else:
                raise WorkspacePrepError(f"unsupported manifest entry kind: {entry.get('kind')!r}")

        observed_files: set[str] = set()
        observed_dirs: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(src_root, followlinks=False):
            rel_dir = Path(dirpath).relative_to(src_root)
            for dname in dirnames:
                dpath = Path(dirpath) / dname
                if dpath.is_symlink():
                    raise WorkspacePrepError(f"unexpected symlink directory: {dpath}")
                rel_s = (rel_dir / dname).as_posix() if rel_dir != Path(".") else dname
                observed_dirs.add(rel_s)
            for fname in filenames:
                fpath = Path(dirpath) / fname
                if fpath.is_symlink() or not stat.S_ISREG(os.lstat(fpath).st_mode):
                    raise WorkspacePrepError(f"unexpected non-regular file: {fpath}")
                rel_s = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
                observed_files.add(rel_s)

        if observed_dirs != expected_dirs:
            raise WorkspacePrepError(f"directory mismatch in input source {name!r}")
        if observed_files != set(expected_files):
            raise WorkspacePrepError(f"file inventory mismatch in input source {name!r}")

        for rel, entry in expected_files.items():
            fpath = src_root.joinpath(*rel.split("/"))
            actual_sha, actual_size = _sha256_file(fpath)
            if actual_size != entry["size"] or actual_sha != entry["sha256"]:
                raise WorkspacePrepError(f"SHA-256 or size mismatch for {name}/{rel}")
            total_files += 1
            total_bytes += actual_size

    actual_source_dirs = {p.name for p in workspace_dir.iterdir()}
    if actual_source_dirs != expected_source_names:
        raise WorkspacePrepError("unexpected extra source directories on input media")

    return manifest, {"preview_sha256": preview_sha, "manifest_sha256": manifest_sha}, total_files, total_bytes


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    chown(path, uid, gid)
    for root, dirs, files in os.walk(path, followlinks=False):
        for d in dirs:
            chown(Path(root) / d, uid, gid)
        for f in files:
            chown(Path(root) / f, uid, gid)


def _init_git_baseline(repo_dir: Path, *, uid: int | None = None, gid: int | None = None,
                       raw_bytes: bool = False) -> None:
    """Create a local baseline commit inside the writable copy so git diff tracks all edits."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(repo_dir.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Night Shift Baseline",
        "GIT_AUTHOR_EMAIL": "baseline@night-shift.local",
        "GIT_COMMITTER_NAME": "Night Shift Baseline",
        "GIT_COMMITTER_EMAIL": "baseline@night-shift.local",
    }

    def run_git(*args: str) -> None:
        kwargs: dict[str, Any] = {
            "cwd": str(repo_dir),
            "env": env,
            "capture_output": True,
            "text": True,
        }
        geteuid = getattr(os, "geteuid", None)
        if os.name == "posix" and uid is not None and gid is not None and geteuid is not None and geteuid() == 0:
            kwargs["user"] = uid
            kwargs["group"] = gid
        res = subprocess.run(["git", *args], check=False, **kwargs)
        if res.returncode != 0:
            raise WorkspacePrepError(f"git {' '.join(args)} failed: {res.stderr.strip()}")

    run_git("init", "-q", "-b", "baseline")
    if raw_bytes:
        run_git("config", "core.autocrlf", "false")
        # Highest precedence, even over a nested .gitattributes from the ISO.
        # Working-tree inputs are already checkout bytes, not clean-filtered
        # blobs. Keep the same bytes in the index, diffs, and checkpoint replay.
        info = repo_dir / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(b"* -text -crlf !eol !filter !working-tree-encoding -ident !diff\n")
        if uid is not None and gid is not None and getattr(os, "geteuid", lambda: -1)() == 0:
            os.chown(info / "attributes", uid, gid)
    # The ISO manifest is already policy-filtered; .gitignore must not drop
    # files that were tracked (or deliberately included) on the host.
    run_git("add", "-A", "-f")
    run_git("commit", "-q", "--allow-empty", "-m", "night-shift-baseline")


def prepare_workspace(
    *,
    input_root: Path,
    work_root: Path,
    workspace_root: Path,
    ready_file: Path,
    owner_user: str | None = None,
    require_read_only_mount: bool = False,
) -> dict[str, Any]:
    """Verify input_root, stage writable sources to work_root, and write ready_file."""
    read_only_verified = False
    if require_read_only_mount:
        read_only_verified = _verify_mount_read_only(input_root)

    manifest, seal, total_files, total_bytes = verify_input_tree(input_root)

    uid: int | None = None
    gid: int | None = None
    if owner_user and os.name == "posix":
        pwd_mod = __import__("pwd")
        pw = pwd_mod.getpwnam(owner_user)
        uid, gid = pw.pw_uid, pw.pw_gid

    if work_root.exists():
        shutil.rmtree(work_root)
    if workspace_root.exists():
        shutil.rmtree(workspace_root)
    work_root.mkdir(parents=True, exist_ok=True)
    workspace_root.mkdir(parents=True, exist_ok=True)
    if uid is not None and gid is not None:
        _chown_tree(work_root, uid, gid)

    source_summary: list[dict[str, Any]] = []
    for source in manifest["sources"]:
        name = source["name"]
        kind = source["kind"]
        access = source["access"]
        input_src = input_root / "workspace" / name
        link_path = workspace_root / name

        if access == "writable":
            dst = work_root / name
            dst.mkdir(parents=True, exist_ok=True)
            for entry in source["entries"]:
                parts = _safe_rel_parts(entry["path"])
                if entry["kind"] == "directory":
                    dst.joinpath(*parts).mkdir(parents=True, exist_ok=True)
                elif entry["kind"] == "file":
                    src_f = input_src.joinpath(*parts)
                    dst_f = dst.joinpath(*parts)
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src_f, dst_f)
                    if os.name == "posix":
                        os.chmod(dst_f, _MODES[entry["mode"]])
            if uid is not None and gid is not None:
                _chown_tree(dst, uid, gid)
            if kind == "git":
                _init_git_baseline(dst, uid=uid, gid=gid, raw_bytes=source.get("input_mode") == "working_tree")
            if os.name == "posix":
                os.symlink(str(dst), str(link_path), target_is_directory=True)
            guest_path = str(dst)
        else:
            if os.name == "posix":
                os.symlink(str(input_src), str(link_path), target_is_directory=True)
            guest_path = str(input_src)

        source_summary.append(
            {
                "name": name,
                "kind": kind,
                "access": access,
                "revision": source.get("revision"),
                "workspace_path": str(link_path),
                "backing_path": guest_path,
                "input_path": str(input_src),
            }
        )

    receipt = {
        "status": "ready",
        "preview_sha256": seal["preview_sha256"],
        "manifest_sha256": seal["manifest_sha256"],
        "total_files": total_files,
        "total_bytes": total_bytes,
        "read_only_verified": read_only_verified,
        "sources": source_summary,
    }
    ready_file.parent.mkdir(parents=True, exist_ok=True)
    ready_file.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(ready_file, 0o644)
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-root", type=Path, default=Path("/mnt/input"))
    parser.add_argument("--work-root", type=Path, default=Path("/work"))
    parser.add_argument("--workspace-root", type=Path, default=Path("/workspace"))
    parser.add_argument(
        "--ready-file",
        type=Path,
        default=Path("/run/night-shift/workspace_ready.json"),
    )
    parser.add_argument("--owner-user", default="night-shift")
    parser.add_argument("--no-mount", action="store_true", help="skip blkid/mount (for local tests)")
    args = parser.parse_args(argv)
    try:
        if not args.no_mount:
            find_and_mount_input_dvd(args.input_root)
        receipt = prepare_workspace(
            input_root=args.input_root,
            work_root=args.work_root,
            workspace_root=args.workspace_root,
            ready_file=args.ready_file,
            owner_user=args.owner_user or None,
            require_read_only_mount=not args.no_mount,
        )
    except (WorkspacePrepError, OSError, KeyError) as exc:
        print(f"prepare_workspace failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
