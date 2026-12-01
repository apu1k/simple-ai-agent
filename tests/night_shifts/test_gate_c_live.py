"""Gate C CLI guardrails without Hyper-V, network, or real provider configuration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from night_shifts import gate_c_live


def test_real_repo_needs_provenance_and_explicit_approval(tmp_path: Path) -> None:
    args = ["--repo", str(tmp_path)]
    with pytest.raises(SystemExit):
        gate_c_live.main(args + ["--preview-only"])
    with pytest.raises(SystemExit):
        gate_c_live.main(args + ["--allow-unpublished", "--provider", "fake", "--task", "read"])


def test_preview_and_stale_approval_do_not_initialize_model_or_vm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        pytest.fail("preview must not initialize a provider or VM")

    repo = gate_c_live._fixture(tmp_path / "repo")
    fake = ModuleType("llm.providers")
    vars(fake).update(PROVIDERS={"fake": object()}, create_llm_client=fail)
    monkeypatch.setitem(sys.modules, "llm.providers", fake)
    monkeypatch.setattr(gate_c_live, "HyperVSandboxController", fail)
    common = ["--repo", str(repo), "--allow-unpublished", "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main(common + ["--preview-only"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "preview_ready"
    assert len(report["preview_sha256"]) == 64 and Path(report["preview_path"]).is_file()
    assert gate_c_live.main(common + ["--approve-preview", "0" * 64, "--worker-sha256", "a" * 64,
                                     "--provider", "fake", "--task", "read"]) == 1
    assert "preview has changed" in capsys.readouterr().err


def test_cli_uses_operator_provider_and_offline_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    model = SimpleNamespace(supports_native_tools=True, supports_native_tool_outputs=False,
                            api_type="chat_completions")
    provider = SimpleNamespace(key="fake", default_model="fake-model")
    fake = ModuleType("llm.providers")

    def make_client(selected: object, model_id: str) -> object:
        assert selected is provider and model_id == "fake-model"
        return model

    vars(fake).update(PROVIDERS={"fake": provider}, create_llm_client=make_client)
    monkeypatch.setitem(sys.modules, "llm.providers", fake)
    monkeypatch.setattr(gate_c_live, "HyperVSandboxController", lambda *_: object())
    repo = gate_c_live._fixture(tmp_path / "repo")
    worker = tmp_path / "worker.vhdx"
    worker.write_bytes(b"unit test placeholder")
    common = ["--repo", str(repo), "--allow-unpublished", "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main(common + ["--preview-only"]) == 0
    digest = json.loads(capsys.readouterr().out)["preview_sha256"]

    def run(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["spec"].network_enabled is False and kwargs["spec"].memory_mb == 4096
        assert kwargs["spec"].cpu_count == 2 and kwargs["approved_preview_sha256"] == digest
        assert callable(kwargs["session_fn"])
        review = kwargs["review_dir"]
        return SimpleNamespace(job_id="job", vm_id="vm", preview_sha256=digest, review_dir=review,
                               session_output={"status": "completed"}, destroyed=True)

    monkeypatch.setattr(gate_c_live, "run_workspace_session", run)
    assert gate_c_live.main(common + ["--approve-preview", digest, "--worker-sha256", "a" * 64,
                                     "--worker-vhdx", str(worker), "--provider", "fake", "--task", "read"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed" and report["provider"] == "fake" and report["destroyed"]


def test_stage_iso_and_attach_staged_keep_vm_lifecycle_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    model = SimpleNamespace(supports_native_tools=True, supports_native_tool_outputs=False,
                            api_type="chat_completions")
    provider = SimpleNamespace(key="fake", default_model="fake-model")
    fake = ModuleType("llm.providers")
    vars(fake).update(PROVIDERS={"fake": provider}, create_llm_client=lambda *_: model)
    monkeypatch.setitem(sys.modules, "llm.providers", fake)
    assert gate_c_live.main(["--fixture", "--stage-iso", "--work-root", str(tmp_path / "runs")]) == 0
    staged = json.loads(capsys.readouterr().out)
    assert staged["status"] == "iso_staged" and Path(staged["iso_path"]).is_file()
    vm_guid = "11111111-2222-3333-4444-555555555555"

    def attach(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["vm_id"] == vm_guid and kwargs["job_id"] == staged["job_id"]
        review = kwargs["review_dir"]
        patch = review / "sources" / "code" / "changes.patch"
        patch.parent.mkdir(parents=True, exist_ok=True)
        patch.write_text("diff --git a/calc.py b/calc.py\n", encoding="utf-8")
        return SimpleNamespace(
            job_id=staged["job_id"], vm_id=vm_guid, preview_sha256=staged["preview_sha256"],
            review_dir=review, session_output={"status": "completed", "fixture_check_passed": True},
            destroyed=False,
        )

    monkeypatch.setattr(gate_c_live, "run_attached_workspace_session", attach)
    assert gate_c_live.main([
        "--attach-staged", staged["staged_path"], "--vm-id", vm_guid,
        "--provider", "fake", "--print-patch",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed" and report["teardown_required"] is True
    assert report["patch_path"] and Path(report["patch_path"]).is_file()
