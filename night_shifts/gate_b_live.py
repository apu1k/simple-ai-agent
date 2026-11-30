"""Live Gate B2+B3+B4 end-to-end verification against a real offline Hyper-V worker VM.

Creates a disposable multi-source fixture (writable git repo + read-only folder
with Unicode binary file and empty directory + writable folder), builds a
read-only NSWORKSPACE ISO, boots the offline worker VHDX, communicates over
AF_HYPERV/AF_VSOCK, verifies manifest integrity, read-only enforcement, patching,
command execution, and result export without mounting any output disk on Windows,
then destroys the VM and verifies the host originals are untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from night_shifts.backends.hyperv import HyperVConfig, HyperVSandboxController
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import load_profile
from night_shifts.gate_b_runner import run_workspace_session
from night_shifts.models import SandboxSpec
from night_shifts.storage import SandboxStore


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _create_live_fixture(root: Path) -> tuple[Path, Path, str, Path]:
    repo = root / "src_code"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Night Shift Gate B")
    _git(repo, "config", "user.email", "gateb@night-shift.local")
    (repo / "calc.py").write_bytes(b"def add(a: int, b: int) -> int:\n    return a - b\n")
    (repo / "check_calc.py").write_bytes(
        b"from calc import add\nassert add(2, 3) == 5, f'got {add(2, 3)}'\nprint('CALC_OK')\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial fixture")

    ro_dir = root / "src_reference"
    ro_dir.mkdir(parents=True)
    (ro_dir / "mésure.bin").write_bytes(b"\x00\x01\x02gate-b\xff" * 128)
    (ro_dir / "empty_subdir").mkdir()

    rw_dir = root / "src_notes"
    rw_dir.mkdir(parents=True)
    (rw_dir / "status.txt").write_bytes(b"before\n")

    profile_path = root / "profile.json"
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
                        "name": "reference",
                        "kind": "folder",
                        "path": str(ro_dir),
                        "access": "read-only",
                    },
                    {
                        "name": "notes",
                        "kind": "folder",
                        "path": str(rw_dir),
                        "access": "writable",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    profile = load_profile(profile_path)
    preview = build_preview(profile)
    preview_path = root / "preview.json"
    preview_path.write_bytes(canonical(preview))
    return profile_path, preview_path, str(preview["preview_sha256"]), repo


def run_live_gate_b_check(
    *,
    worker_vhdx: Path,
    work_root: Path,
    worker_sha256: str | None = None,
    connect_timeout_seconds: float = 90.0,
) -> dict[str, Any]:
    """Execute one full live Gate B2+B3+B4 verification run and return a summary dict."""
    base_sha = worker_sha256 or _sha256_file(worker_vhdx)
    work_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="gate-b-live-", dir=work_root))

    profile_path, preview_path, approved, repo = _create_live_fixture(run_dir / "fixture")
    before_calc_sha = _sha256_file(repo / "calc.py")

    controller = HyperVSandboxController(
        HyperVConfig(
            base_image=worker_vhdx,
            base_image_sha256=base_sha,
            workspace_root=run_dir / "vms",
        ),
        SandboxStore(run_dir / "sandboxes.json"),
    )

    def live_session(transport: FramedSocketTransport, _hello: dict[str, Any]) -> dict[str, Any]:
        # 1. Confirm read-only source rejects writes.
        ro_write = transport.request_json(
            {
                "op": "write_file",
                "args": {"source": "reference", "path": "forbidden.txt", "content": "nope"},
            }
        )
        if ro_write.get("ok") is not False or ro_write.get("error", {}).get("code") != "read_only_source":
            raise RuntimeError(f"expected read_only_source rejection, got: {ro_write!r}")

        # 2. Confirm Unicode file in read-only source is visible via list_files.
        ro_list = transport.request_json({"op": "list_files", "args": {"source": "reference"}})
        if not ro_list.get("ok") or "mésure.bin" not in ro_list["data"]["files"]:
            raise RuntimeError(f"expected mésure.bin in reference source, got: {ro_list!r}")

        # 3. Patch calc.py in writable git source and add an untracked file.
        patch_resp = transport.request_json(
            {
                "op": "apply_patch",
                "args": {
                    "source": "code",
                    "path": "calc.py",
                    "find": "return a - b",
                    "replace": "return a + b",
                },
            }
        )
        if not patch_resp.get("ok"):
            raise RuntimeError(f"apply_patch failed: {patch_resp!r}")

        new_file = transport.request_json(
            {
                "op": "write_file",
                "args": {"source": "code", "path": "evidence.txt", "content": "gate-b-ok\n"},
            }
        )
        if not new_file.get("ok"):
            raise RuntimeError(f"write_file failed: {new_file!r}")

        # 4. Update writable folder source.
        note_resp = transport.request_json(
            {
                "op": "write_file",
                "args": {"source": "notes", "path": "status.txt", "content": "after\n"},
            }
        )
        if not note_resp.get("ok"):
            raise RuntimeError(f"notes write_file failed: {note_resp!r}")

        # 5. Run python3 inside the offline VM to verify the fix.
        cmd_resp = transport.request_json(
            {
                "op": "run_command",
                "args": {"source": "code", "argv": ["python3", "check_calc.py"]},
            }
        )
        if not cmd_resp.get("ok") or cmd_resp["data"]["exit_code"] != 0:
            raise RuntimeError(f"guest check_calc.py failed: {cmd_resp!r}")
        if cmd_resp["data"]["stdout"].strip() != "CALC_OK":
            raise RuntimeError(f"unexpected guest stdout: {cmd_resp['data']!r}")

        return {
            "ro_rejected": True,
            "unicode_listed": True,
            "guest_check_stdout": cmd_resp["data"]["stdout"].strip(),
        }

    review_dir = run_dir / "review"
    result = run_workspace_session(
        profile=load_profile(profile_path),
        preview_path=preview_path,
        approved_preview_sha256=approved,
        controller=controller,
        review_dir=review_dir,
        spec=SandboxSpec(cpu_count=2, memory_mb=2048, disk_gb=20, network_enabled=False),
        iso_dir=run_dir / "iso",
        session_fn=live_session,
        connect_timeout_seconds=connect_timeout_seconds,
        require_read_only_mount=True,
    )

    after_calc_sha = _sha256_file(repo / "calc.py")
    if after_calc_sha != before_calc_sha:
        raise RuntimeError("host fixture repo was modified unexpectedly")

    patch_text = (review_dir / "sources" / "code" / "changes.patch").read_text(encoding="utf-8")
    if "-    return a - b" not in patch_text or "+    return a + b" not in patch_text:
        raise RuntimeError("exported git patch did not contain expected diff")
    untracked_file = review_dir / "sources" / "code" / "untracked" / "evidence.txt"
    if untracked_file.read_text(encoding="utf-8") != "gate-b-ok\n":
        raise RuntimeError("exported untracked file content mismatch")
    changed_note = review_dir / "sources" / "notes" / "changed" / "status.txt"
    if changed_note.read_text(encoding="utf-8") != "after\n":
        raise RuntimeError("exported writable folder file mismatch")

    return {
        "status": "passed",
        "job_id": result.job_id,
        "vm_id": result.vm_id,
        "preview_sha256": result.preview_sha256,
        "manifest_sha256": result.manifest_sha256,
        "total_files": result.total_files,
        "total_bytes": result.total_bytes,
        "guest_kernel": result.guest_hello.get("kernel"),
        "guest_python": result.guest_hello.get("python_version"),
        "read_only_verified": result.guest_hello.get("workspace", {}).get("read_only_verified"),
        "exported_sources": list(result.exported_sources),
        "review_dir": str(review_dir),
        "host_originals_untouched": True,
        "destroyed": result.destroyed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--worker-vhdx",
        type=Path,
        default=Path(r"D:\NightShift\worker-v1\worker-v1.vhdx"),
    )
    parser.add_argument(
        "--work-root",
        type=Path,
        default=Path(r"D:\NightShift\gate-b-live"),
    )
    parser.add_argument("--worker-sha256", default=None)
    parser.add_argument("--connect-timeout", type=float, default=90.0)
    args = parser.parse_args(argv)
    try:
        report = run_live_gate_b_check(
            worker_vhdx=args.worker_vhdx,
            work_root=args.work_root,
            worker_sha256=args.worker_sha256,
            connect_timeout_seconds=args.connect_timeout,
        )
    except Exception as exc:
        print(f"Live Gate B check failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
