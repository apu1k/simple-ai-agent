"""Regression tests for 24h in-VM reliability: WIP save-points, fixed verify_command, temp cleanup, cost/epoch persistence."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

import pytest

from editing.model import resolve_sandbox_verify_source, validate_sandbox_verification
from llm.base import LLMResponse, NativeToolCall
from night_shifts.gate_c_agent import make_gate_c_session
from night_shifts.sandbox_checkpoints import (
    cleanup_guest_temp,
    create_guest_wip_snapshot,
    run_guest_verify_command,
)
from night_shifts.sandbox_compaction import WorkingCheckpoint
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxLimits, SandboxQueue


def test_validate_and_resolve_sandbox_verification():
    assert validate_sandbox_verification("  pytest -q  ", "code") == ("pytest -q", "code")
    assert validate_sandbox_verification("", "") == ("", "")
    for bad_cmd in ("pytest\nrm -rf /", "a\0b", "x" * 513):
        with pytest.raises(ValueError, match="verify_command"):
            validate_sandbox_verification(bad_cmd, "code")
    for bad_src in ("../escape", "Bad Source", "-dash"):
        with pytest.raises(ValueError, match="verify_source"):
            validate_sandbox_verification("pytest", bad_src)
    assert resolve_sandbox_verify_source("", ["code", "docs"]) == "code"
    assert resolve_sandbox_verify_source("docs", ["code", "docs"]) == "docs"
    with pytest.raises(ValueError, match="writable verify_source"):
        resolve_sandbox_verify_source("readonly", ["code"])


def test_queue_persists_cost_epoch_and_migrates_legacy_db(tmp_path):
    db = tmp_path / "queue.sqlite3"
    queue = SandboxQueue(db)
    job = queue.enqueue(ApprovedSandboxJob(
        profile_json="{}", preview_sha256="a" * 64, provider="openai", model="gpt-6.2-sol",
        task_prompt="Work", work_root=tmp_path / "work", review_dir=tmp_path / "review",
        limits=SandboxLimits(verify_command="pytest -q", verify_source="code"),
    ))
    assert job.request.limits.verify_command == "pytest -q"
    assert job.request.limits.verify_source == "code"
    assert job.estimated_cost_usd == 0.0 and job.epoch == 0

    claimed = queue.claim_next_job("runner-1")
    assert claimed is not None and claimed.job_id == job.job_id
    queue.renew_lease(job.job_id, "runner-1", steps=8, tool_calls=12, compactions=1, estimated_cost_usd=1.25, epoch=1)
    updated = queue.get(job.job_id)
    assert updated.estimated_cost_usd == 1.25 and updated.epoch == 1
    # Monotonic MAX keeps prior higher spend/epoch intact.
    queue.renew_lease(job.job_id, "runner-1", steps=4, estimated_cost_usd=0.5, epoch=0)
    updated = queue.get(job.job_id)
    assert updated.estimated_cost_usd == 1.25 and updated.epoch == 1

    # Confirm schema migration adds columns cleanly if absent.
    legacy_db = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """CREATE TABLE sandbox_jobs (
                job_id TEXT PRIMARY KEY, status TEXT NOT NULL, cleanup_status TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, started_at REAL, finished_at REAL,
                runner_id TEXT, lease_expires_at REAL, cancellation_requested INTEGER NOT NULL DEFAULT 0,
                profile_json TEXT NOT NULL, preview_sha256 TEXT NOT NULL, preview_summary_json TEXT NOT NULL,
                provider TEXT NOT NULL, model TEXT NOT NULL, task_prompt TEXT NOT NULL,
                work_root TEXT NOT NULL, review_dir TEXT NOT NULL, limits_json TEXT NOT NULL,
                policy_json TEXT NOT NULL DEFAULT '{}', model_settings_json TEXT NOT NULL DEFAULT '{}',
                depends_on_job_id TEXT, sandbox_id TEXT, vm_id TEXT, steps INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0, compactions INTEGER NOT NULL DEFAULT 0,
                last_heartbeat_at REAL, session_status TEXT, error_code TEXT,
                allow_sensitive_names INTEGER NOT NULL DEFAULT 0, resume_count INTEGER NOT NULL DEFAULT 0
            )"""
        )
    migrated = SandboxQueue(legacy_db)
    with sqlite3.connect(migrated.path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sandbox_jobs)")}
    assert {"estimated_cost_usd", "epoch"} <= cols


def test_working_checkpoint_round_trips_wip_ref_and_verification():
    ver = {"command": "pytest -q", "source": "code", "ok": True, "exit_code": 0, "output_tail": "3 passed"}
    cp = WorkingCheckpoint(
        epoch=2, step=16, goal_progress=["done"], files_and_decisions=["a.py"],
        verified_state=["pytest"], dead_ends=[], next_step="wrap up",
        git_status_short="M a.py", git_diff_stat="a.py | 2 +", steering_notes=[],
        wip_ref={"code": "refs/ai-agent/wip/epoch-002"}, verification=ver,
    )
    restored = WorkingCheckpoint.from_dict(cp.to_dict())
    assert restored.wip_ref == {"code": "refs/ai-agent/wip/epoch-002"}
    assert restored.verification == ver
    with pytest.raises(ValueError, match="wip_ref"):
        WorkingCheckpoint.from_dict({**cp.to_dict(), "wip_ref": {"code": "refs/heads/main"}})


class _StubTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def request_json(self, payload: dict[str, Any], *, timeout_seconds: float = 30.0) -> dict[str, Any]:
        self.calls.append(payload)
        return self.handler(payload)


def test_guest_wip_snapshot_verify_and_temp_cleanup():
    oid = "a" * 40

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        op = payload["op"]
        args = payload.get("args", {})
        if op == "hello":
            return {"ok": True, "data": {"workspace": {"sources": [
                {"name": "code", "access": "writable", "workspace_path": "/workspace/code"},
            ]}}}
        argv = args.get("argv", [])
        if "stash" in argv:
            return {"ok": True, "data": {"exit_code": 0, "stdout": oid + "\n", "stderr": ""}}
        if "update-ref" in argv:
            assert argv == ["git", "update-ref", "refs/ai-agent/wip/epoch-004", oid]
            return {"ok": True, "data": {"exit_code": 0, "stdout": "", "stderr": ""}}
        if argv[:1] == ["/bin/bash"]:
            return {"ok": True, "data": {"exit_code": 0, "stdout": "4 passed", "stderr": ""}}
        if argv[:1] == ["/usr/bin/python3"]:
            return {"ok": True, "data": {"exit_code": 0, "stdout": "3\n", "stderr": ""}}
        return {"ok": False, "error": "unexpected"}

    transport = _StubTransport(handler)
    assert create_guest_wip_snapshot(transport, ["code"], epoch=4) == {"code": "refs/ai-agent/wip/epoch-004"}
    ver = run_guest_verify_command(transport, "code", "pytest -q")
    assert ver == {"command": "pytest -q", "source": "code", "ok": True, "timed_out": False,
                   "exit_code": 0, "output_tail": "4 passed"}
    assert cleanup_guest_temp(transport) == {"cleaned": 3, "ok": True}


class _SeqClient:
    api_type = "chat"
    supports_native_tools = True
    supports_native_tool_outputs = True

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.last_usage = {"input_tokens": 1000, "output_tokens": 200, "cached_input_tokens": 0}
        self.resets = 0

    def reset_conversation(self) -> None:
        self.resets += 1

    def chat(self, messages, tools=None, tool_choice=None) -> str | LLMResponse:
        if tools is None:
            return json.dumps({
                "goal_progress": ["step 1 done"], "files_and_decisions": ["app.py"],
                "verified_state": ["pytest"], "dead_ends": [], "next_step": "finish",
            })
        return self._responses.pop(0)

    def submit_tool_outputs(self, outputs, tools=None, tool_choice=None) -> str | LLMResponse:
        return self._responses.pop(0)


def test_gate_c_session_reports_cost_epoch_and_deduplicates_completion_verification():
    verify_calls = 0

    def handler(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal verify_calls
        op = payload["op"]
        args = payload.get("args", {})
        if op == "export_results":
            return {"ok": True, "data": {
                "sources": [{"source": "code", "kind": "git", "patch": "",
                             "patch_sha256": hashlib.sha256(b"").hexdigest(), "untracked_files": []}],
                "total_exported_bytes": 0,
            }}
        if op == "run_command":
            argv = args.get("argv", [])
            if argv[:1] == ["/bin/bash"]:
                verify_calls += 1
                return {"ok": True, "data": {"exit_code": 0, "stdout": "all green", "stderr": ""}}
            return {"ok": True, "data": {"exit_code": 0, "stdout": "", "stderr": ""}}
        if op == "list_files":
            return {"ok": True, "data": {"files": ["app.py"]}}
        return {"ok": True, "data": {}}

    transport = _StubTransport(handler)
    client = _SeqClient([
        LLMResponse(None, [NativeToolCall("c1", "list_files", {"source": "code"})]),
        LLMResponse(None, [NativeToolCall("c2", "list_files", {"source": "code"})]),
        LLMResponse("All done.", []),
    ])
    progress_events: list[dict[str, Any]] = []
    wip_seen: list[dict[str, Any]] = []

    def on_epoch(meta: dict[str, Any]) -> dict[str, str]:
        wip_seen.append(meta)
        return {"code": "refs/ai-agent/wip/epoch-001"}

    session = make_gate_c_session(
        client=client, task_prompt="Check repo", max_steps=6, max_tool_calls=10,
        compact_every_steps=2, keep_recent_steps=1, model_name="gpt-6.2-sol",
        verify_command="pytest -q", verify_source="code",
        on_progress=progress_events.append, on_epoch_checkpoint=on_epoch,
    )
    result = session(
        transport,
        {"workspace": {"sources": [{"name": "code", "kind": "git", "access": "writable"}]}},
    )
    assert result["status"] == "completed"
    assert result["epoch"] == 1
    assert result["estimated_cost_usd"] > 0
    assert result["verification"]["ok"] is True
    assert result["last_checkpoint"]["wip_ref"] == {"code": "refs/ai-agent/wip/epoch-001"}
    # Because export fingerprint didn't change between epoch 1 and completion, verify ran once!
    assert verify_calls == 1
    assert any(event.get("epoch") == 1 and event.get("estimated_cost_usd", 0) > 0 for event in progress_events)
