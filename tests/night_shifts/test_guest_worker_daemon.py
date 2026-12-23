"""End-to-end tests for guest prepare_workspace + worker_daemon over socketpair."""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import load_profile
from night_shifts.gate_b_stage import stage_workspace
from night_shifts.guest.prepare_workspace import WorkspacePrepError, prepare_workspace
from night_shifts.guest.worker_daemon import GuestWorkerHandler, serve_connection

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _stage_fixture(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "src_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    ro_dir = tmp_path / "src_ro"
    ro_dir.mkdir()
    (ro_dir / "data.txt").write_bytes(b"immutable-data\n")

    rw_dir = tmp_path / "src_notes"
    rw_dir.mkdir()
    (rw_dir / "notes.txt").write_bytes(b"initial note\n")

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
    preview_path = tmp_path / "preview.json"
    preview_path.write_bytes(canonical(preview))
    approved = str(preview["preview_sha256"])

    input_root = tmp_path / "mounted_input"
    stage_workspace(profile, preview_path, approved, input_root)
    return input_root, approved


def test_prepare_workspace_rejects_tampered_byte(tmp_path: Path) -> None:
    input_root, _ = _stage_fixture(tmp_path)
    target = input_root / "workspace" / "reference" / "data.txt"
    target.write_text("tampered!\n", encoding="utf-8")

    with pytest.raises(WorkspacePrepError, match="SHA-256 or size mismatch"):
        prepare_workspace(
            input_root=input_root,
            work_root=tmp_path / "work",
            workspace_root=tmp_path / "workspace",
            ready_file=tmp_path / "run" / "ready.json",
        )


def test_worker_daemon_full_rpc_cycle(tmp_path: Path) -> None:
    input_root, approved = _stage_fixture(tmp_path)
    ready_file = tmp_path / "run" / "workspace_ready.json"
    ready = prepare_workspace(
        input_root=input_root,
        work_root=tmp_path / "work",
        workspace_root=tmp_path / "workspace",
        ready_file=ready_file,
    )
    assert ready["preview_sha256"] == approved
    assert ready["total_files"] == 3

    handler = GuestWorkerHandler(ready)
    host_sock, guest_sock = socket.socketpair()
    thread = threading.Thread(target=serve_connection, args=(guest_sock, handler), daemon=True)
    thread.start()

    client = FramedSocketTransport(host_sock)
    try:
        # 1. hello
        hello = client.request_json({"op": "hello"})
        assert hello["ok"] is True
        assert hello["data"]["workspace"]["preview_sha256"] == approved

        # 2. list_files + read_file + search_text
        listed = client.request_json({"op": "list_files", "args": {"source": "code"}})
        assert listed["ok"] is True
        assert listed["data"]["files"] == ["app.py"]

        read_ro = client.request_json(
            {"op": "read_file", "args": {"source": "reference", "path": "data.txt"}}
        )
        assert read_ro["ok"] is True
        assert read_ro["data"]["content"] == "immutable-data\n"

        found = client.request_json(
            {"op": "search_text", "args": {"source": "code", "query": "greet"}}
        )
        assert found["ok"] is True
        assert found["data"]["matches"][0]["path"] == "app.py"

        # 3. Read-only source rejects writes and commands
        bad_write = client.request_json(
            {
                "op": "write_file",
                "args": {"source": "reference", "path": "evil.txt", "content": "nope"},
            }
        )
        assert bad_write["ok"] is False
        assert bad_write["error"]["code"] == "read_only_source"

        # 4. Patch writable git source + add untracked file + edit writable folder
        patched = client.request_json(
            {
                "op": "apply_patch",
                "args": {
                    "source": "code",
                    "path": "app.py",
                    "find": "return 'hello'",
                    "replace": "return 'night-shift'",
                },
            }
        )
        assert patched["ok"] is True

        created = client.request_json(
            {
                "op": "write_file",
                "args": {"source": "code", "path": "extra.txt", "content": "new file\n"},
            }
        )
        assert created["ok"] is True

        note_edit = client.request_json(
            {
                "op": "write_file",
                "args": {"source": "notes", "path": "notes.txt", "content": "updated note\n"},
            }
        )
        assert note_edit["ok"] is True

        # 5. Run a real command inside the writable source
        cmd = client.request_json(
            {
                "op": "run_command",
                "args": {
                    "source": "code",
                    "argv": [sys.executable, "-c", "import app; print(app.greet())"],
                },
            }
        )
        assert cmd["ok"] is True
        assert cmd["data"]["exit_code"] == 0
        assert cmd["data"]["stdout"].strip() == "night-shift"

        # 6. Export results (git diff + untracked + writable folder diff)
        exported = client.request_json({"op": "export_results"})
        assert exported["ok"] is True
        by_src = {s["source"]: s for s in exported["data"]["sources"]}
        assert "reference" not in by_src
        assert "-    return 'hello'" in by_src["code"]["patch"]
        assert "+    return 'night-shift'" in by_src["code"]["patch"]
        assert [f["path"] for f in by_src["code"]["untracked_files"]] == ["extra.txt"]
        assert base64.b64decode(by_src["notes"]["changed_files"][0]["content_b64"]) == b"updated note\n"

        # 7. Clean shutdown
        bye = client.request_json({"op": "shutdown"})
        assert bye["ok"] is True
        assert bye["data"]["status"] == "shutting_down"
    finally:
        client.close()
        guest_sock.close()
        thread.join(timeout=5.0)

    assert handler.should_shutdown is True
