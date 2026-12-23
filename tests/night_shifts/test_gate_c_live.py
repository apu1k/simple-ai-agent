"""Gate C CLI guardrails without Hyper-V, network, or real provider configuration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from night_shifts import gate_c_live
from night_shifts.gate_b_preview import canonical
from night_shifts.gate_b_profile import load_profile
from night_shifts.gate_b_runner import write_review_bundle

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_VM_GUID = "11111111-2222-3333-4444-555555555555"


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


def test_use_broker_wires_fixed_lifecycle_without_opening_local_worker_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = gate_c_live._fixture(tmp_path / "repo")
    broker = SimpleNamespace(is_installed=lambda: True)
    monkeypatch.setattr(gate_c_live, "SandboxBrokerClient", lambda: broker)
    monkeypatch.setattr(gate_c_live, "HyperVSandboxController", lambda *_: pytest.fail("used direct Hyper-V"))
    monkeypatch.setattr(gate_c_live, "_init_model_session", lambda *_, **__: ("fake", "model", object()))
    common = ["--repo", str(repo), "--allow-unpublished", "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main(common + ["--preview-only"]) == 0
    digest = json.loads(capsys.readouterr().out)["preview_sha256"]

    def run(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["controller"].client is broker
        assert kwargs["spec"].network_enabled is False
        return SimpleNamespace(job_id="job", vm_id=_VM_GUID, preview_sha256=digest, review_dir=kwargs["review_dir"],
                               session_output={"status": "completed"}, destroyed=True)

    monkeypatch.setattr(gate_c_live, "run_workspace_session", run)
    args = common + ["--use-broker", "--approve-preview", digest, "--provider", "fake", "--task", "read"]
    assert gate_c_live.main(args) == 0
    assert json.loads(capsys.readouterr().out)["destroyed"] is True
    with pytest.raises(SystemExit):
        gate_c_live.main(args + ["--worker-vhdx", str(tmp_path / "untrusted.vhdx")])


@pytest.mark.parametrize("legacy", [False, True])
def test_stage_iso_and_attach_staged_keep_vm_lifecycle_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], legacy: bool,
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
    vm_guid = _VM_GUID
    if legacy:
        staged_path = Path(staged["staged_path"])
        payload = json.loads(staged_path.read_bytes())
        payload.pop("source_paths")
        staged_path.write_bytes(canonical(payload))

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
    assert report["patch_paths"] == {"code": report["patch_path"]}


def _write_profile(path: Path, *sources: dict[str, Any]) -> Path:
    path.write_bytes(canonical({"version": 1, "max_bytes": 1024 * 1024, "sources": sources}))
    return path


def _folder(path: Path, name: str, access: str = "read-only") -> dict[str, str]:
    path.mkdir(parents=True)
    (path / "context.txt").write_text("Context for the model.\n", encoding="utf-8")
    return {"name": name, "kind": "folder", "path": str(path), "access": access}


def test_profile_preview_stage_attach_and_cli_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = gate_c_live._fixture(tmp_path / "repo")
    profile_path = _write_profile(
        tmp_path / "operator.json",
        {"name": "app", "kind": "git", "path": str(repo), "access": "writable", "allow_unpublished": True},
        _folder(tmp_path / "notes", "notes", "writable"),
        _folder(tmp_path / "docs", "docs"),
    )
    original_profile = load_profile(profile_path)
    model = object()
    fake = ModuleType("llm.providers")
    vars(fake).update(PROVIDERS={"fake": SimpleNamespace(key="fake", default_model="fake-model")},
                      create_llm_client=lambda *_: model)
    monkeypatch.setitem(sys.modules, "llm.providers", fake)
    common = ["--profile", str(profile_path), "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main(common + ["--preview-only"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert [(item["name"], item["access"]) for item in preview["sources"]] == [
        ("app", "writable"), ("notes", "writable"), ("docs", "read-only"),
    ]
    digest = preview["preview_sha256"]
    assert gate_c_live.main(common + ["--stage-iso", "--approve-preview", digest]) == 0
    staged_report = json.loads(capsys.readouterr().out)
    assert Path(staged_report["iso_path"]).is_file()
    staged = json.loads(Path(staged_report["staged_path"]).read_bytes())
    saved = Path(staged["profile_path"])
    assert saved == Path(staged["run_dir"]) / "profile.json"
    assert saved.read_bytes() == canonical(json.loads(saved.read_bytes()))
    assert load_profile(saved) == original_profile
    assert staged["source_paths"] == [str(source.path.resolve()) for source in original_profile.sources]
    assert "repo_path" not in staged
    profile_path.unlink()  # Attachment uses the profile that was actually staged.

    def make_session(**kwargs: Any) -> Any:
        assert kwargs == {
            "client": model, "task_prompt": "add a test", "max_steps": 80, "max_tool_calls": 300,
            "deadline_seconds": 1200, "compact_trigger_bytes": 64 * 1024, "keep_recent_steps": 6,
        }
        return lambda *_: {"status": "completed"}

    def attach(**kwargs: Any) -> SimpleNamespace:
        assert kwargs["vm_id"] == _VM_GUID and kwargs["profile"] == original_profile
        assert kwargs["iso_info"]["preview_sha256"] == digest
        session_output = kwargs["session_fn"](None, {})
        review = kwargs["review_dir"]
        patch = review / "sources" / "app" / "changes.patch"
        patch.parent.mkdir(parents=True)
        patch.write_bytes(b"diff --git a/calc.py b/calc.py\n")
        return SimpleNamespace(job_id=staged_report["job_id"], vm_id=_VM_GUID, preview_sha256=digest,
                               review_dir=review, session_output=session_output, destroyed=False)

    monkeypatch.setattr(gate_c_live, "make_gate_c_session", make_session)
    monkeypatch.setattr(gate_c_live, "run_attached_workspace_session", attach)
    attach_args = ["--attach-staged", staged_report["staged_path"], "--vm-id", _VM_GUID, "--provider", "fake"]
    assert gate_c_live.main(attach_args) == 1
    assert "requires --task" in capsys.readouterr().err
    assert gate_c_live.main(attach_args + ["--review-dir", str(tmp_path / "docs" / "review"), "--task", "add a test"]) == 1
    assert "must not overlap" in capsys.readouterr().err
    assert gate_c_live.main(attach_args + [
        "--task", "add a test", "--print-patch", "--max-steps", "80", "--max-tool-calls", "300",
        "--deadline-seconds", "1200", "--compact-trigger-kb", "64", "--keep-recent-steps", "6",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed" and report["teardown_required"]
    assert report["patch_paths"] == {"app": report["patch_path"]}
    assert Path(report["patch_path"]).is_file()


@pytest.mark.parametrize("flags", [
    ["--upstream", "refs/remotes/origin/main"], ["--allow-unpublished"],
    ["--revision", "HEAD"], ["--exclude", "**/.env*"],
])
def test_profile_rejects_repo_specific_flags(flags: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        gate_c_live._parse_args(["--profile", "example.json", "--preview-only", *flags])
    assert "edit the profile instead" in capsys.readouterr().err


def test_profile_requires_explicit_approval_and_default_limits() -> None:
    argv = ["--profile", "example.json"]
    with pytest.raises(SystemExit):
        gate_c_live._parse_args([*argv, "--stage-iso"])
    with pytest.raises(SystemExit):
        gate_c_live._parse_args([*argv, "--provider", "fake", "--task", "inspect"])
    args = gate_c_live._parse_args([*argv, "--preview-only"])
    assert (args.max_steps, args.max_tool_calls, args.deadline_seconds) == (96, 200, 900)
    assert (args.compact_trigger_kb, args.keep_recent_steps) == (512, 4)
    assert args.worker_vhdx == Path(r"D:\NightShift\worker-v2\worker-v2.vhdx")


@pytest.mark.parametrize("overlap", ["work", "review", "review_parent"])
def test_profile_rejects_outputs_overlapping_secondary_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], overlap: str,
) -> None:
    secondary = tmp_path / "parent" / "other"
    profile_path = _write_profile(tmp_path / "operator.json", _folder(tmp_path / "first", "first"),
                                  _folder(secondary, "other"))
    work = secondary / "runs" if overlap == "work" else tmp_path / "runs"
    args = ["--profile", str(profile_path), "--work-root", str(work), "--preview-only"]
    if overlap != "work":
        args.extend(["--review-dir", str(secondary / "review" if overlap == "review" else secondary.parent)])
    assert gate_c_live.main(args) == 1
    assert "directory must" in capsys.readouterr().err and not work.exists()


def test_profile_cannot_stage_a_sensitive_secondary_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    other = tmp_path / "other"
    profile_path = _write_profile(tmp_path / "operator.json", _folder(tmp_path / "first", "first"),
                                  _folder(other, "other"))
    (other / ".env").write_text("synthetic marker", encoding="utf-8")
    argv = ["--profile", str(profile_path), "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main([*argv, "--preview-only"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["sources"][1]["sensitive_name_warnings"] == [".env"]
    assert gate_c_live.main([*argv, "--stage-iso", "--approve-preview", preview["preview_sha256"]]) == 1
    assert "credential-like paths" in capsys.readouterr().err
    assert not list((tmp_path / "runs").rglob("*.iso"))


def test_read_only_profile_exports_only_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    profile_path = _write_profile(tmp_path / "operator.json", _folder(tmp_path / "docs", "docs"))
    argv = ["--profile", str(profile_path), "--work-root", str(tmp_path / "runs")]
    assert gate_c_live.main([*argv, "--preview-only"]) == 0
    digest = json.loads(capsys.readouterr().out)["preview_sha256"]
    assert gate_c_live.main([*argv, "--stage-iso", "--approve-preview", digest]) == 0
    staged_report = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(gate_c_live, "_init_model_session", lambda *a, **kw: ("fake", "fake-model", object()))

    def attach(**kwargs: Any) -> SimpleNamespace:
        assert all(source.access == "read-only" for source in kwargs["profile"].sources)
        status = {"status": "completed", "final_response": "Reviewed."}
        review = kwargs["review_dir"]
        write_review_bundle(review, job_id=kwargs["job_id"], preview_sha256=digest, manifest_sha256="-",
                            guest_hello={}, exported={"sources": [], "total_exported_bytes": 0},
                            session_output=status, expected_sources={})
        return SimpleNamespace(job_id=kwargs["job_id"], vm_id=_VM_GUID, preview_sha256=digest,
                               review_dir=review, session_output=status, destroyed=False)

    monkeypatch.setattr(gate_c_live, "run_attached_workspace_session", attach)
    assert gate_c_live.main([
        "--attach-staged", staged_report["staged_path"], "--vm-id", _VM_GUID,
        "--provider", "fake", "--task", "inspect", "--print-patch",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed" and report["patch_path"] is None and report["patch_paths"] == {}
    summary = json.loads(Path(report["summary_path"]).read_bytes())
    assert summary["sources"] == [] and summary["session_output"]["final_response"] == "Reviewed."
