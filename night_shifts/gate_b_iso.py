"""Unelevated Gate B2 input packager: build a read-only Rock Ridge ISO from an approved B1 preview.

Packages the reviewed workspace, ``manifest.json``, and ``sealed.json`` into a
non-bootable ISO 9660 Level 3 + Rock Ridge 1.09 image without administrator
privileges, Windows VHDX mounting, or exFAT limitations. Hyper-V attaches the
resulting ISO as a virtual DVD, enforcing read-only access at the hypervisor
layer while preserving POSIX paths, Unicode names, empty directories, and
executable file modes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from night_shifts.gate_b_files import open_directory
from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_profile import PreviewError, Profile, load_profile, portable
from night_shifts.gate_b_stage import SealedWorkspace, stage_workspace

VOLUME_LABEL = "NSWORKSPACE"
_CHUNK_BYTES = 1024 * 1024
_DIR_MODE = 0o040555
_META_FILE_MODE = 0o100444
_FILE_MODES = {
    "100644": 0o100644,
    "100755": 0o100755,
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_iso_member(reader: Any, rr_path: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with reader.open_file_from_iso(rr_path=rr_path) as stream:
        while chunk := stream.read(_CHUNK_BYTES):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _build_iso_from_staged(staged_root: Path, output_iso: Path, *, frozen: SealedWorkspace | None = None) -> dict[str, Any]:
    import pycdlib  # type: ignore[import-not-found]

    manifest_path = staged_root / "manifest.json"
    seal_path = staged_root / "sealed.json"
    if frozen is None:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
        seal_bytes = seal_path.read_bytes()
    else:
        manifest = frozen.review.manifest
        seal = {"manifest_sha256": frozen.review.manifest_sha256, "preview_sha256": frozen.review.preview_sha256}
        seal_bytes = canonical(seal)

    iso = pycdlib.PyCdlib()
    iso.new(
        interchange_level=3,
        vol_ident=VOLUME_LABEL,
        rock_ridge="1.09",
    )
    dir_counter = 0
    file_counter = 0
    # Maps logical POSIX directory path (e.g. "workspace/code/src") -> ISO path (e.g. "/W/D1/D2")
    dir_iso_paths: dict[str, str] = {"": ""}

    def ensure_dir(rel_parts: tuple[str, ...]) -> str:
        nonlocal dir_counter
        current_key = ""
        current_iso = ""
        for part in rel_parts:
            next_key = f"{current_key}/{part}" if current_key else part
            existing = dir_iso_paths.get(next_key)
            if existing is None:
                dir_counter += 1
                next_iso = f"{current_iso}/D{dir_counter}"
                iso.add_directory(iso_path=next_iso, rr_name=part, file_mode=_DIR_MODE)
                dir_iso_paths[next_key] = next_iso
                current_iso = next_iso
            else:
                current_iso = existing
            current_key = next_key
        return current_iso

    total_files = 0
    total_bytes = 0
    expected_files: dict[str, tuple[int, int, str]] = {}
    expected_dirs: set[str] = set()

    def track_dir(rel_parts: tuple[str, ...]) -> str:
        iso_path = ensure_dir(rel_parts)
        for depth in range(1, len(rel_parts) + 1):
            expected_dirs.add("/" + "/".join(rel_parts[:depth]))
        return iso_path

    try:
        iso.add_file(
            str(manifest_path),
            iso_path="/MANIFEST.JSN;1",
            rr_name="manifest.json",
            file_mode=_META_FILE_MODE,
        )
        iso.add_file(
            str(seal_path),
            iso_path="/SEALED.JSN;1",
            rr_name="sealed.json",
            file_mode=_META_FILE_MODE,
        )
        track_dir(("workspace",))

        for source in manifest["sources"]:
            source_name = source["name"]
            track_dir(("workspace", source_name))
            source_root = staged_root / "workspace" / source_name

            for entry in source["entries"]:
                rel_parts = tuple(entry["path"].split("/"))
                if entry["kind"] == "directory":
                    track_dir(("workspace", source_name, *rel_parts))
                elif entry["kind"] == "file":
                    parent_iso = track_dir(("workspace", source_name, *rel_parts[:-1]))
                    file_counter += 1
                    file_mode = _FILE_MODES.get(entry["mode"])
                    if file_mode is None:
                        raise PreviewError(f"unsupported file mode in manifest: {entry['mode']!r}")
                    disk_file = source_root.joinpath(*rel_parts)
                    iso.add_file(
                        str(disk_file),
                        iso_path=f"{parent_iso}/F{file_counter};1",
                        rr_name=rel_parts[-1],
                        file_mode=file_mode,
                    )
                    rr_path = f"/workspace/{source_name}/{entry['path']}"
                    expected_files[rr_path] = (entry["size"], file_mode, entry["sha256"])
                    total_files += 1
                    total_bytes += entry["size"]
                else:
                    raise PreviewError(f"unsupported manifest entry kind: {entry['kind']!r}")

        with output_iso.open("x+b") as handle:
            iso.write_fp(handle)
    finally:
        iso.close()

    _verify_iso(
        output_iso=output_iso,
        expected_manifest_sha=seal["manifest_sha256"],
        expected_seal_bytes=seal_bytes,
        expected_dirs=expected_dirs,
        expected_files=expected_files,
    )

    return {
        "status": "built",
        "path": str(output_iso),
        "iso_sha256": _sha256_file(output_iso),
        "manifest_sha256": seal["manifest_sha256"],
        "preview_sha256": seal["preview_sha256"],
        "total_files": total_files,
        "total_bytes": total_bytes,
    }


def _verify_iso(
    *,
    output_iso: Path,
    expected_manifest_sha: str,
    expected_seal_bytes: bytes,
    expected_dirs: set[str],
    expected_files: dict[str, tuple[int, int, str]],
) -> None:
    import pycdlib  # type: ignore[import-not-found]

    reader = pycdlib.PyCdlib()
    reader.open(str(output_iso))
    try:
        label = reader.pvd.volume_identifier.rstrip(b" ")
        if label != VOLUME_LABEL.encode("ascii"):
            raise PreviewError(f"unexpected ISO volume label: {label!r}")
        if not reader.has_rock_ridge():
            raise PreviewError("built ISO is missing Rock Ridge metadata")
        if reader.eltorito_boot_catalog is not None:
            raise PreviewError("built workspace ISO must not be bootable")

        manifest_sha, _ = _sha256_iso_member(reader, "/manifest.json")
        if manifest_sha != expected_manifest_sha:
            raise PreviewError("ISO /manifest.json digest mismatch")

        with reader.open_file_from_iso(rr_path="/sealed.json") as stream:
            actual_seal = stream.read(len(expected_seal_bytes) + 1)
        if actual_seal != expected_seal_bytes:
            raise PreviewError("ISO /sealed.json content mismatch")

        observed_dirs: set[str] = set()
        observed_files: set[str] = set()
        for dirname, dirlist, filelist in reader.walk(rr_path="/"):
            prefix = "" if dirname == "/" else dirname
            for dname in dirlist:
                observed_dirs.add(f"{prefix}/{dname}")
            for fname in filelist:
                observed_files.add(f"{prefix}/{fname}")

        # Rock Ridge relocates directories deeper than 8 levels under /rr_moved.
        if observed_dirs - {"/rr_moved"} != expected_dirs:
            raise PreviewError("ISO directory tree does not match approved manifest")
        expected_all_files = set(expected_files) | {"/manifest.json", "/sealed.json"}
        if observed_files != expected_all_files:
            raise PreviewError("ISO file inventory does not match approved manifest")

        for rr_path, (exp_size, exp_mode, exp_sha) in expected_files.items():
            record = reader.get_record(rr_path=rr_path)
            if record.is_symlink():
                raise PreviewError(f"unexpected symlink in ISO: {rr_path}")
            rock_ridge = getattr(record, "rock_ridge", None)
            if rock_ridge is None:
                raise PreviewError(f"missing Rock Ridge entry for {rr_path}")
            actual_mode = rock_ridge.get_file_mode()
            if actual_mode != exp_mode:
                raise PreviewError(
                    f"ISO mode mismatch for {rr_path}: {oct(actual_mode)} != {oct(exp_mode)}"
                )
            actual_sha, actual_size = _sha256_iso_member(reader, rr_path)
            if actual_size != exp_size or actual_sha != exp_sha:
                raise PreviewError(f"ISO readback digest mismatch for {rr_path}")
    finally:
        reader.close()


def _check_iso_path(output_iso: Path) -> None:
    if not output_iso.is_absolute() or ".." in output_iso.parts or len(output_iso.parts) < 3:
        raise PreviewError("output ISO must be an absolute path inside a local work folder")
    if output_iso.suffix.lower() != ".iso":
        raise PreviewError("output path must have an .iso extension")
    portable(output_iso.parts[1:])


def build_frozen_input_iso(snapshot: SealedWorkspace, output_iso: Path) -> dict[str, Any]:
    """Package the immutable approval-time payload without consulting any live source."""
    _check_iso_path(output_iso)
    if output_iso.is_relative_to(snapshot.path):
        raise PreviewError("output ISO must not be inside the frozen snapshot")
    with open_directory(output_iso.parent):
        if os.path.lexists(output_iso):
            raise PreviewError("output ISO already exists")
        snapshot.verify_payload()
        try:
            return _build_iso_from_staged(snapshot.path, output_iso, frozen=snapshot)
        except BaseException:
            output_iso.unlink(missing_ok=True)
            raise


def build_input_iso(
    profile: Profile,
    preview_path: Path,
    approved: str,
    output_iso: Path,
    *,
    staging_parent: Path | None = None,
) -> dict[str, Any]:
    """Stage an approved preview, package it as a read-only ISO, and verify readback."""
    _check_iso_path(output_iso)
    parent = output_iso.parent
    with open_directory(parent):
        for source in profile.sources:
            with open_directory(source.path):
                if any(p.samefile(source.path) for p in output_iso.parents):
                    raise PreviewError("output ISO must not be placed inside a source directory")
        if output_iso.exists():
            raise PreviewError(f"output ISO already exists: {str(output_iso)!r}")

        work_parent = staging_parent if staging_parent is not None else parent
        temp_wrapper = Path(tempfile.mkdtemp(prefix="ns-iso-stage-", dir=work_parent))
        staged_dir = temp_wrapper / "staged"
        iso_created = False
        try:
            stage_workspace(profile, preview_path, approved, staged_dir)
            iso_created = True
            return _build_iso_from_staged(staged_dir, output_iso)
        except BaseException:
            if iso_created and output_iso.exists():
                try:
                    os.unlink(output_iso)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(temp_wrapper, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="workspace profile JSON")
    parser.add_argument("preview", type=Path, help="full saved B1 preview JSON")
    parser.add_argument("output_iso", type=Path, help="new local .iso path (never overwritten)")
    parser.add_argument(
        "--approve-preview-sha256",
        required=True,
        help="SHA-256 of the exact preview the operator reviewed",
    )
    args = parser.parse_args(argv)
    try:
        result = build_input_iso(
            load_profile(args.profile),
            args.preview,
            args.approve_preview_sha256,
            args.output_iso,
        )
    except (PreviewError, OSError, ImportError, RecursionError, ValueError) as exc:
        msg = str(exc).encode("ascii", "backslashreplace").decode("ascii")
        print(f"Gate B ISO build failed: {msg}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
