"""End-to-end host+guest tests for Gate B2/B3/B4 runner (offline socketpair)."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

import pycdlib  # type: ignore[import-not-found]
import pytest

from llm.base import LLMResponse, NativeToolCall, NativeToolOutput
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import load_profile
from night_shifts.gate_b_runner import GateBRunError, run_workspace_session, write_review_bundle
from night_shifts.gate_c_agent import make_gate_c_session
from night_shifts.guest.prepare_workspace import prepare_workspace
from night_shifts.guest.worker_daemon import GuestWorkerHandler, serve_connection
from night_shifts.models import SandboxRecord, SandboxSpec

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _extract_iso_to_dir(iso_path: Path, dest: Path) -> None:
    """Simulate Linux mounting the built Rock Ridge ISO onto /mnt/input."""
    reader = pycdlib.PyCdlib()
    reader.open(str(iso_path))
    try:
        for dirname, dirlist, filelist in reader.walk(rr_path="/"):
            prefix = "" if dirname == "/" else dirname
            for dname in dirlist:
                rel = f"{prefix}/{dname}".lstrip("/")
                if rel == "rr_moved":
                    continue
                (dest / rel).mkdir(parents=True, exist_ok=True)
            for fname in filelist:
                rr = f"{prefix}/{fname}"
                out = dest / rr.lstrip("/")
                out.parent.mkdir(parents=True, exist_ok=True)
                with reader.open_file_from_iso(rr_path=rr) as stream:
                    out.write_bytes(stream.read())
    finally:
        reader.close()


class FakeWorkspaceController:
    def __init__(self, guest_root: Path) -> None:
        self.guest_root = guest_root
        self.created_iso: Path | None = None
        self.destroyed_ids: list[str] = []
        self._thread: threading.Thread | None = None
        self._guest_sock: socket.socket | None = None
        self._host_sock: socket.socket | None = None

    def create(
        self,
        *,
        job_id: str,
        spec: SandboxSpec,
        input_iso: Path | None = None,
    ) -> SandboxRecord:
        assert input_iso is not None and input_iso.is_file()
        self.created_iso = input_iso
        # Extract the built ISO just as the guest VM mounts it read-only.
        mounted = self.guest_root / "mnt_input"
        _extract_iso_to_dir(input_iso, mounted)
        ready = prepare_workspace(
            input_root=mounted,
            work_root=self.guest_root / "work",
            workspace_root=self.guest_root / "workspace",
            ready_file=self.guest_root / "run" / "ready.json",
        )
        # Simulate Linux ST_RDONLY verification receipt.
        ready["read_only_verified"] = True
        handler = GuestWorkerHandler(ready)
        host_sock, guest_sock = socket.socketpair()
        self._host_sock = host_sock
        self._guest_sock = guest_sock
        self._thread = threading.Thread(target=serve_connection, args=(guest_sock, handler), daemon=True)
        return SandboxRecord(job_id=job_id, backend="hyperv", spec=spec)

    def vm_id(self, sandbox: SandboxRecord) -> str:
        return "11111111-2222-3333-4444-555555555555"

    def start(self, sandbox: SandboxRecord) -> None:
        assert self._thread is not None
        self._thread.start()

    def connect(self, _vm_id: str) -> FramedSocketTransport:
        assert self._host_sock is not None
        return FramedSocketTransport(self._host_sock)

    def destroy(self, sandbox: SandboxRecord) -> None:
        self.destroyed_ids.append(sandbox.sandbox_id)
        if self._guest_sock is not None:
            self._guest_sock.close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


@pytest.mark.parametrize("model_session", [False, True])
def test_gate_b_runner_full_iso_to_review_bundle(tmp_path: Path, model_session: bool) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "buggy add")

    ro_dir = tmp_path / "spec_docs"
    ro_dir.mkdir()
    (ro_dir / "spec.txt").write_text("add must return a + b\n", encoding="utf-8")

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
                        "name": "docs",
                        "kind": "folder",
                        "path": str(ro_dir),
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
    approved = str(preview["preview_sha256"])

    controller = FakeWorkspaceController(tmp_path / "guest")
    review_dir = tmp_path / "review_out"

    def fix_bug(transport: FramedSocketTransport, _hello: dict[str, Any]) -> dict[str, Any]:
        resp = transport.request_json(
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
        assert resp["ok"] is True
        return {"patched": True}

    class FixClient:
        supports_native_tools = True
        supports_native_tool_outputs = True
        api_type = "responses"

        def chat(self, messages: list[dict], tools: list[dict] | None = None,
                 tool_choice: str | dict | None = None) -> LLMResponse:
            return LLMResponse(None, [NativeToolCall("fix", "apply_patch", {
                "source": "code", "path": "calc.py", "find": "return a - b", "replace": "return a + b",
            })])

        def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> str:
            assert len(tool_outputs) == 1 and tool_outputs[0].call_id == "fix"
            assert not tool_outputs[0].is_error
            return "Changed calc."

    result = run_workspace_session(
        profile=profile,
        preview_path=preview_path,
        approved_preview_sha256=approved,
        controller=controller,
        review_dir=review_dir,
        transport_factory=controller.connect,
        session_fn=make_gate_c_session(client=FixClient(), task_prompt="Fix calc.") if model_session else fix_bug,
    )

    assert result.destroyed is True
    assert result.exported_sources == ("code",)
    assert result.preview_sha256 == approved
    assert controller.created_iso is not None
    assert not controller.created_iso.exists()  # temp ISO cleaned up
    assert len(controller.destroyed_ids) == 1

    patch_text = (review_dir / "sources" / "code" / "changes.patch").read_text(encoding="utf-8")
    assert "-    return a - b" in patch_text
    assert "+    return a + b" in patch_text
    if model_session:
        summary = json.loads((review_dir / "summary.json").read_bytes())
        assert summary["session_output"]["status"] == "completed"
        assert summary["session_output"]["tool_calls"] == 1
    # Original host repo was never touched.
    assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["../escape.txt", ".GIT/config", "NUL.txt", "file.txt ", "file:stream"])
def test_write_review_bundle_rejects_path_traversal(tmp_path: Path, path: str) -> None:
    with pytest.raises(GateBRunError, match="disallowed component"):
        write_review_bundle(
            tmp_path / "bad_review",
            job_id="j1",
            preview_sha256="a" * 64,
            manifest_sha256="b" * 64,
            guest_hello={},
            exported={
                "sources": [
                    {
                        "source": "code",
                        "kind": "git",
                        "patch": "",
                        "patch_sha256": hashlib.sha256(b"").hexdigest(),
                        "untracked_files": [
                            {
                                "path": path,
                                "content_b64": "aGVsbG8=",
                            }
                        ],
                    }
                ]
            },
        )


@pytest.mark.parametrize("name", ["c:outside", "nul", "Code", "unexpected"])
def test_write_review_bundle_rejects_unapproved_source(tmp_path: Path, name: str) -> None:
    with pytest.raises(GateBRunError):
        write_review_bundle(
            tmp_path / "review", job_id="job", preview_sha256="a" * 64, manifest_sha256="b" * 64,
            guest_hello={}, exported={"sources": [{"source": name, "kind": "folder"}], "total_exported_bytes": 0},
            expected_sources={"code": "git"},
        )
    assert not (tmp_path / "review" / "summary.json").exists()


def test_write_review_bundle_rejects_missing_file_digest(tmp_path: Path) -> None:
    with pytest.raises(GateBRunError, match="SHA-256 mismatch"):
        write_review_bundle(
            tmp_path / "review", job_id="job", preview_sha256="a" * 64, manifest_sha256="b" * 64,
            guest_hello={}, exported={"sources": [{"source": "code", "kind": "folder", "changed_files": [
                {"path": "hello.txt", "size": 5, "content_b64": "aGVsbG8="},
            ]}], "total_exported_bytes": 5},
            expected_sources={"code": "folder"},
        )
