"""Tests for unelevated Gate B2 read-only Rock Ridge workspace ISO packaging."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pycdlib  # type: ignore[import-not-found]
import pytest

from night_shifts.gate_b_iso import VOLUME_LABEL, build_input_iso, main
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import PreviewError, load_profile

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "hello.py").write_text("print('hi')\n", encoding="utf-8", newline="\n")
    nested = repo / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h" / "i" / "j"
    nested.mkdir(parents=True)
    (nested / "deep.txt").write_text("deep content\n", encoding="utf-8", newline="\n")
    (repo / "run.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "update-index", "--chmod=+x", "run.sh")
    _git(repo, "commit", "-m", "initial")


def _write_profile_and_preview(tmp_path: Path) -> tuple[Path, Path, str, Path]:
    repo = tmp_path / "repo"
    _make_git_repo(repo)

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "mésure.bin").write_bytes(b"\x00\x01\x02hello\xff" * 64)
    (data_dir / "empty.txt").write_bytes(b"")
    (data_dir / "empty_subdir").mkdir()

    profile_path = tmp_path / "profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {
                        "name": "code",
                        "kind": "git",
                        "path": str(repo),
                        "access": "writable",
                        "allow_unpublished": True,
                    },
                    {
                        "name": "assets",
                        "kind": "folder",
                        "path": str(data_dir),
                        "access": "read-only",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    profile = load_profile(profile_path)
    preview = build_preview(profile)
    preview_path = tmp_path / "preview.json"
    preview_path.write_bytes(canonical(preview))
    return profile_path, preview_path, str(preview["preview_sha256"]), data_dir


def test_build_input_iso_multi_source_round_trip(tmp_path: Path) -> None:
    profile_path, preview_path, approved, _ = _write_profile_and_preview(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    iso_path = out_dir / "workspace.iso"

    result = build_input_iso(load_profile(profile_path), preview_path, approved, iso_path)

    assert result["status"] == "built"
    assert result["path"] == str(iso_path)
    assert result["preview_sha256"] == approved
    assert result["total_files"] == 5
    assert len(result["iso_sha256"]) == 64
    assert iso_path.is_file()
    # Temp staging directory should be cleaned up.
    assert list(out_dir.iterdir()) == [iso_path]

    reader = pycdlib.PyCdlib()
    reader.open(str(iso_path))
    try:
        assert reader.pvd.volume_identifier.rstrip(b" ") == VOLUME_LABEL.encode("ascii")
        assert reader.has_rock_ridge()
        assert reader.eltorito_boot_catalog is None

        run_rec = reader.get_record(rr_path="/workspace/code/run.sh")
        assert run_rec.rock_ridge.get_file_mode() == 0o100755

        hello_rec = reader.get_record(rr_path="/workspace/code/hello.py")
        assert hello_rec.rock_ridge.get_file_mode() == 0o100644

        with reader.open_file_from_iso(
            rr_path="/workspace/code/a/b/c/d/e/f/g/h/i/j/deep.txt"
        ) as stream:
            assert stream.read() == b"deep content\n"

        with reader.open_file_from_iso(rr_path="/workspace/assets/mésure.bin") as stream:
            assert stream.read() == b"\x00\x01\x02hello\xff" * 64

        with reader.open_file_from_iso(rr_path="/workspace/assets/empty.txt") as stream:
            assert stream.read() == b""

        empty_dir_rec = reader.get_record(rr_path="/workspace/assets/empty_subdir")
        assert empty_dir_rec.is_dir()
    finally:
        reader.close()


def test_build_input_iso_refuses_overwrite(tmp_path: Path) -> None:
    profile_path, preview_path, approved, _ = _write_profile_and_preview(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    iso_path = out_dir / "existing.iso"
    iso_path.write_bytes(b"original")

    with pytest.raises(PreviewError, match="already exists"):
        build_input_iso(load_profile(profile_path), preview_path, approved, iso_path)

    assert iso_path.read_bytes() == b"original"


def test_build_input_iso_refuses_post_review_change(tmp_path: Path) -> None:
    profile_path, preview_path, approved, data_dir = _write_profile_and_preview(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    iso_path = out_dir / "tampered.iso"

    # Flip one byte after preview was generated.
    target = data_dir / "mésure.bin"
    raw = bytearray(target.read_bytes())
    raw[0] ^= 0xFF
    target.write_bytes(bytes(raw))

    with pytest.raises(PreviewError, match="changed after review"):
        build_input_iso(load_profile(profile_path), preview_path, approved, iso_path)

    assert not iso_path.exists()
    assert list(out_dir.iterdir()) == []


def test_build_input_iso_refuses_non_iso_extension(tmp_path: Path) -> None:
    profile_path, preview_path, approved, _ = _write_profile_and_preview(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    bad_path = out_dir / "workspace.vhdx"

    with pytest.raises(PreviewError, match=r"\.iso extension"):
        build_input_iso(load_profile(profile_path), preview_path, approved, bad_path)


def test_cli_main_builds_and_reports_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile_path, preview_path, approved, _ = _write_profile_and_preview(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    iso_path = out_dir / "cli.iso"

    code = main(
        [
            str(profile_path),
            str(preview_path),
            str(iso_path),
            "--approve-preview-sha256",
            approved,
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "built"
    assert payload["preview_sha256"] == approved
    assert iso_path.is_file()
