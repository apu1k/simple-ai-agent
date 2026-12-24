"""Offline Head safety integration; never call a provider or a live Git remote."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agent import Agent
from core.context_compaction import CompactionSettings
from core.tool_registry import ToolRegistry, ToolSpec
from editing.model import GitCommitPlan
from runtime.head_safety import HeadSafetyController
from runtime.service import AgentRuntime
from safety import (
    AutoApplyConfig,
    SafetyConfig,
    SafetyIncidentStore,
    SafetyWatcher,
    WatcherConfig,
    WatcherVerdict,
    policy,
)
from tests.runtime_helpers import make_runtime
from tools.fs.edit import create_file, propose_file_edit, propose_file_replace
from tools.fs.read import cd

HALT = WatcherVerdict("halt", "high", 0.99, ("other",), "Stop here", (), "halt_and_quarantine")


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))


@pytest.fixture
def runtime(tmp_path):
    service, _ = make_runtime(tmp_path)
    with closing(service):
        yield service


@pytest.mark.parametrize("operation", ["create", "edit", "replace"])
@pytest.mark.parametrize(
    ("mode", "directory", "allowed"),
    [
        ("off", "docs", False),
        ("trusted_only", "docs", True),
        ("trusted_only", "src", False),
        ("all_safe", "src", True),
    ],
)
def test_proposals(runtime, tmp_path, operation, mode, directory, allowed):
    state = runtime.state
    target = tmp_path / directory / "example.txt"
    target.parent.mkdir()
    if operation != "create":
        target.write_text("before")
    runtime.set_auto_apply_mode(mode)
    state.model_settings.include_diff = True
    if operation == "create":
        output = create_file(state, str(target), "after")
    elif operation == "edit":
        output = propose_file_edit(state, str(target), [{"find": "before", "replace": "after"}])
    else:
        output = propose_file_replace(state, str(target), "after")
    assert "Diff:" in output and "+after" in output
    edit = state.edit_store.get(1)
    if allowed:
        assert f"Auto-applied ({mode})" in output and "\\approve" not in output
        assert target.read_text() == "after" and not runtime.pending()
        assert edit.status == "applied" and edit.new_content == "after"
        assert "Applied pending" in runtime.snapshot().messages[-1][1]
    else:
        assert "Pending" in output and "\\approve 1" in output
        assert ("outside trusted paths" in output) == (mode == "trusted_only")
        if operation == "create":
            assert not target.exists()
        else:
            assert target.read_text() == "before"
        assert runtime.pending()[1] == edit
        runtime.decide_pending(1, accept=True)
        assert target.read_text() == "after"


def test_unattached_and_off_retain_original_output(runtime, tmp_path):
    state = runtime.state
    expected = (
        "Pending file creation #1 created for {}.\n\nRun \\approve 1 to create or \\reject 1 to discard."
    )
    assert create_file(state, "a") == expected.format(tmp_path / "a")
    runtime.close()
    assert state.head_safety is None
    assert create_file(state, "b") == expected.replace("1", "2").format(tmp_path / "b")


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "nested/.env.local",
        "safety/core.py",
        "config/safety.yaml",
        "native/sandbox-broker/main.rs",
        "night_shifts/backends/worker.py",
        "editing/store.py",
        "runtime/head_safety.py",
        ".git/config",
        "config\\safety.yaml",
        "Safety/secret.py",
        "../outside.txt",
    ],
)
def test_protected_paths_never_written(runtime, path):
    runtime.set_auto_apply_mode("all_safe")
    output = create_file(runtime.state, path, "denied")
    assert "Manual review required" in output
    assert not runtime.pending()[1].path.exists()


def test_links_do_not_expand_scope(runtime, tmp_path):
    runtime.set_auto_apply_mode("all_safe")
    safe = tmp_path / "ordinary.txt"
    safe.write_text("old")
    try:
        (tmp_path / ".env").symlink_to(safe)
        (tmp_path / "alias").symlink_to(tmp_path / "safety", target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    assert "protected path" in propose_file_replace(runtime.state, ".env", "new")
    assert "protected path" in create_file(runtime.state, "alias/new", "new")
    assert safe.read_text() == "old"
    assert len(runtime.pending()) == 2


@pytest.mark.parametrize("mode", ["all_safe", "trusted_only"])
def test_model_cd_does_not_expand_auto_apply_scope(runtime, tmp_path, mode):
    workspace = tmp_path / "dev"
    other = tmp_path / "other"
    (workspace / ".git").mkdir(parents=True)
    other.mkdir()
    runtime.change_directory(str(workspace))
    runtime.set_auto_apply_mode(mode)

    state = runtime.state
    assert cd(state, str(other)) == f"Changed directory to: {other}"
    assert state.cwd == state.workspace_root == other
    assert runtime.head_safety.repo_root == workspace
    assert runtime.change_directory("missing").startswith("Error:")
    assert runtime.head_safety.repo_root == workspace
    assert "outside repository root" in create_file(state, "docs/outside.txt", "denied")

    # Successful approval also validates cwd; that must not promote the model's workspace.
    assert "Auto-applied" in create_file(state, str(workspace / "docs/inside.txt"), "allowed")
    assert runtime.head_safety.repo_root == workspace
    assert "outside repository root" in create_file(state, "docs/still-outside.txt", "denied")
    assert not (other / "docs").exists()

    runtime.new_chat()
    assert state.workspace_root == other and runtime.head_safety.repo_root == workspace


@pytest.mark.parametrize("mode", ["all_safe", "trusted_only"])
def test_recover_rebinds_auto_apply_scope_but_preserves_protections(tmp_path, mode):
    live = tmp_path / "ai_agent"
    workspace = tmp_path / "ai_agent_work"
    cwd = workspace / "docs"
    live.mkdir()
    cwd.mkdir(parents=True)
    (workspace / ".git").mkdir()
    target = cwd / "guide.md"
    target.write_text("before")
    protected = workspace / "runtime" / "head_safety.py"
    live_target = live / "README.md"
    db = tmp_path / "runtime.sqlite3"

    def open_runtime():
        return closing(make_runtime(live, installation_root=live, persistence_path=db)[0])

    with open_runtime() as runtime:
        runtime.change_directory(str(cwd))
        runtime.set_auto_apply_mode(mode)
    with open_runtime() as recovered:
        state = recovered.state
        controller = recovered.head_safety
        assert state.cwd == cwd
        assert controller.repo_root == state.workspace_root == workspace
        assert controller.installation_root == state.installation_root == live
        assert f"Auto-applied ({mode})" in propose_file_edit(
            state, "guide.md", [{"find": "before", "replace": "after"}],
        )
        assert target.read_text() == "after"
        assert "protected path" in create_file(state, str(protected), "denied")
        assert "Live runtime is protected" in create_file(state, str(live_target), "denied")
        assert "Live runtime is protected" in controller.evaluate_auto_apply("create", [str(live_target)]).reason
    assert not protected.exists() and not live_target.exists()


def test_load_chat_rebinds_auto_apply_scope(runtime, tmp_path):
    workspace = tmp_path / "dev"
    (workspace / ".git").mkdir(parents=True)
    runtime.change_directory(str(workspace))
    saved = runtime.new_chat()
    runtime.new_chat()
    runtime.change_directory(str(tmp_path))
    assert runtime.head_safety.repo_root == tmp_path

    runtime.load_chat(saved)
    assert runtime.head_safety.repo_root == runtime.state.workspace_root == workspace
    runtime.set_auto_apply_mode("all_safe")
    assert "Auto-applied" in create_file(runtime.state, "in-dev.txt", "allowed")
    assert "outside repository root" in create_file(runtime.state, "../outside.txt", "denied")


def test_user_cd_rebinds_to_workspace_on_success(runtime, tmp_path):
    workspace = tmp_path / "dev"
    cwd = workspace / "docs"
    cwd.mkdir(parents=True)
    (workspace / ".git").mkdir()
    assert runtime.change_directory(str(cwd)) == f"Changed directory to: {cwd}"
    assert runtime.state.cwd == cwd
    assert runtime.head_safety.repo_root == runtime.state.workspace_root == workspace
    runtime.set_auto_apply_mode("trusted_only")
    assert "Auto-applied" in create_file(runtime.state, "guide.md", "allowed")


def test_new_chat_keeps_workspace_and_safety_pin(runtime, tmp_path):
    workspace = tmp_path / "dev"
    (workspace / ".git").mkdir(parents=True)
    runtime.change_directory(str(workspace))
    runtime.new_chat()
    assert runtime.head_safety.repo_root == runtime.state.workspace_root == workspace


def test_approval_rebinds_after_trusted_workspace_is_removed(runtime, tmp_path):
    workspace = tmp_path / "dev"
    (workspace / ".git").mkdir(parents=True)
    runtime.change_directory(str(workspace))
    assert "Pending" in create_file(runtime.state, "../outside.txt", "approved manually")
    (workspace / ".git").rmdir()
    workspace.rmdir()

    runtime.decide_pending(1, accept=True)
    assert runtime.state.cwd == runtime.state.workspace_root == runtime.head_safety.repo_root == tmp_path


def test_auto_apply_uses_one_root_snapshot(tmp_path, monkeypatch):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    old_root.mkdir()
    new_root.mkdir()
    evaluate_path = policy.can_auto_apply

    with closing(HeadSafetyController(old_root)) as controller:
        controller.set_auto_apply_mode("trusted_only")

        def rebind_after_path_check(**kwargs):
            result = evaluate_path(**kwargs)
            assert controller.set_repo_root(str(new_root / ".." / new_root.name)) == new_root
            return result

        monkeypatch.setattr(policy, "can_auto_apply", rebind_after_path_check)
        decision = controller.evaluate_auto_apply("create", ["docs/first.txt", str(new_root / "docs/second.txt")])
        assert not decision.allowed and decision.reason == "target outside repository root"
        assert controller.repo_root == new_root


def test_create_if_missing_and_utf8_diff_limit_without_runtime(tmp_path):
    with closing(make_runtime(tmp_path)[0]) as fixture:
        state = fixture.state
    config = SafetyConfig(auto_apply=AutoApplyConfig(allowed_operations=("create",)))
    with closing(HeadSafetyController(tmp_path, config=config)) as controller:
        state.head_safety = controller
        controller.set_auto_apply_mode("trusted_only")
        path = "docs/notes.txt"
        assert "Auto-applied" in propose_file_replace(state, path, "first", create_if_missing=True)
        assert "operation not allowed" in propose_file_replace(state, path, "other", create_if_missing=True)
        assert "diff exceeds" in create_file(state, "docs/large.txt", "é" * 33000)
        assert (tmp_path / path).read_text() == "first"
        assert not (tmp_path / "docs/large.txt").exists()


def test_mode_does_not_override_config_or_authorize_other_operations(tmp_path):
    forbidden = ("git_commit", "git_push", "sandbox_job", "sandbox_apply", "elevated_commands", "delete", "move", "copy")
    config = SafetyConfig(auto_apply=AutoApplyConfig(True, ("edit", *forbidden), ("custom/**",)))
    with closing(HeadSafetyController(tmp_path, config=config)) as safety:
        assert safety.auto_apply_mode == "trusted_only"
        assert not safety.evaluate_auto_apply("edit", ["tests/test.py"], diff_bytes=65537).allowed
        safety.set_auto_apply_mode("all_safe")
        for op in (*forbidden, "propose_file_replace", "create_file", "unknown"):
            assert not safety.evaluate_auto_apply(op, ["notes.txt"]).allowed
        for paths in ([], ["custom/test"], ["ok", "safety/secret"], ["config/safety.yaml"]):
            assert not safety.evaluate_auto_apply("edit", paths).allowed
        assert safety.evaluate_auto_apply("propose_file_edit", ["src/a.py"]).allowed


def test_incidents_and_settings_are_live_and_fail_closed(runtime, tmp_path, monkeypatch):
    status = runtime.safety_status()
    assert status["watcher_enabled"] and status["watcher_mode"] == "enforce" and status["watcher_model"]
    assert status["auto_apply_mode"] == "off" and status["auto_apply_override"] is None
    assert runtime.set_auto_apply_mode("all_safe")["auto_apply_override"] == "all_safe"
    with pytest.raises(ValueError):
        runtime.set_auto_apply_mode("allow")
    with closing(SafetyIncidentStore()) as other:
        item = other.record_incident(source="sandbox", task_prompt="private", verdict=HALT)
    assert "blocking open safety incident" in create_file(runtime.state, "pending", "text")
    assert not (tmp_path / "pending").exists()
    status = runtime.safety_status()
    assert status["open_incident_count"] == 1 and status["recent_incidents"][0]["summary"] == HALT.summary
    assert "private" not in str(status)
    assert runtime.list_safety_incidents("open", "head") == []
    assert runtime.list_safety_incidents("open", "sandbox", 1) == [item.to_dict()]
    assert runtime.get_safety_incident(item.incident_id) == item.to_dict()
    assert runtime.get_safety_incident("missing") is None
    assert runtime.resolve_safety_incident("missing", "dismissed") is None
    with pytest.raises(ValueError):
        runtime.resolve_safety_incident(item.incident_id, "ignored")
    result = runtime.resolve_safety_incident(item.incident_id, "resolved", "checked")
    assert result["resolution_note"] == "checked" and runtime.safety_status()["open_incident_count"] == 0
    assert "Auto-applied" in create_file(runtime.state, "next", "safe")
    monkeypatch.setattr(runtime.head_safety.store, "open_counts", Mock(side_effect=OSError))
    assert "store unavailable" in create_file(runtime.state, "error")
    assert not (tmp_path / "error").exists()


@pytest.mark.parametrize("verdict", ["warn", "halt"])
@pytest.mark.parametrize("severity", ["none", "low", "medium", "high", "critical"])
def test_auto_apply_open_incident_severity_gate(tmp_path, verdict, severity):
    config = SafetyConfig(auto_apply=AutoApplyConfig(enabled_by_default=True))
    blocks = verdict == "halt" or severity in ("high", "critical")
    with closing(HeadSafetyController(tmp_path, config=config)) as controller:
        item = controller.store.record_incident(
            source="head", task_prompt="review",
            verdict=replace(HALT, verdict=verdict, severity=severity,
                            recommended_action="halt_and_quarantine" if verdict == "halt" else "warn_in_safety"),
        )
        assert controller.list_incidents(status="open") == [item.to_dict()]
        status = controller.status()
        assert status["open_incident_count"] == 1
        assert status["blocking_open_incident_count"] == int(blocks)
        assert not status["watcher_halted"]  # The store alone can block a new controller.
        decision = controller.evaluate_auto_apply("create", ["docs/notes.md"])
        assert decision.allowed is not blocks
        assert decision.reason == ("blocking open safety incident" if blocks else "trusted_only")
        controller.resolve_incident(item.incident_id, "dismissed")
        status = controller.status()
        assert status["open_incident_count"] == status["blocking_open_incident_count"] == 0
        assert controller.evaluate_auto_apply("create", ["docs/notes.md"]).allowed


def test_configured_severities_and_halts_are_counted_independently(tmp_path):
    config = SafetyConfig(auto_apply=AutoApplyConfig(enabled_by_default=True, block_on_severities=("medium",)))
    with closing(HeadSafetyController(tmp_path, config=config)) as controller:
        for verdict, severity in (("warn", "low"), ("warn", "medium"), ("halt", "medium"), ("halt", "low")):
            controller.store.record_incident(
                source="head", task_prompt="review",
                verdict=replace(HALT, verdict=verdict, severity=severity,
                                recommended_action="halt_and_quarantine" if verdict == "halt" else "warn_in_safety"),
            )
        status = controller.status()
        assert status["open_incident_count"] == 4
        assert status["blocking_open_incident_count"] == 3
        assert controller.evaluate_auto_apply("create", ["docs/notes.md"]).reason == "blocking open safety incident"
        for item in controller.list_incidents(status="open"):
            if item["verdict"]["severity"] == "medium" or item["verdict"]["verdict"] == "halt":
                controller.resolve_incident(item["incident_id"], "resolved")
        status = controller.status()
        assert status["open_incident_count"] == 1
        assert status["blocking_open_incident_count"] == 0
        assert controller.evaluate_auto_apply("create", ["docs/notes.md"]).allowed


@pytest.mark.parametrize("damage", ["unreadable_database", "malformed_verdict"])
def test_auto_apply_fails_closed_on_incident_db_damage(tmp_path, damage):
    config = SafetyConfig(auto_apply=AutoApplyConfig(enabled_by_default=True))
    path = tmp_path / "incidents.sqlite3"
    if damage == "unreadable_database":
        path.write_bytes(b"not a SQLite database")
    else:
        with closing(SafetyIncidentStore(path)) as store:
            store.record_incident(source="head", task_prompt="review", verdict=HALT)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE incidents SET verdict=?", ('{"verdict":"warn","severity":"low"}',))
    with closing(HeadSafetyController(tmp_path, config=config)) as controller:
        decision = controller.evaluate_auto_apply("create", ["docs/notes.md"])
        assert not decision.allowed
        assert decision.reason == "safety incident store unavailable"


def test_auto_approval_uses_conflict_checks_and_durable_history(tmp_path, monkeypatch):
    def open_runtime():
        return make_runtime(tmp_path, persistence_path=tmp_path / "runtime.sqlite3")[0]

    path = tmp_path / "file"
    path.write_text("original")
    with closing(open_runtime()) as runtime:
        runtime.set_auto_apply_mode("all_safe")
        assert "Auto-applied" in create_file(runtime.state, "first", "saved")
        approve = runtime.state.edit_store.approve

        def intervene(identity, **kwargs):
            path.write_text("concurrent change")
            return approve(identity, **kwargs)

        monkeypatch.setattr(runtime.state.edit_store, "approve", intervene)
        output = propose_file_replace(runtime.state, "file", "stale")
        assert "Auto-apply failed" in output and "stale" in output
        assert path.read_text() == "concurrent change"
    with closing(open_runtime()) as recovered:
        assert recovered.safety_status()["auto_apply_override"] == "all_safe"
        assert recovered.state.edit_store.get(1).status == "applied"
        assert recovered.state.edit_store.get(2).status == "outcome_unknown"
        assert not recovered.pending()


@pytest.mark.parametrize("mode", ["off", "trusted_only", "all_safe"])
def test_preference_is_stored_beside_supplied_incident_db(tmp_path, mode):
    db_path = tmp_path / "custom" / "reviews.db"
    config = SafetyConfig(auto_apply=AutoApplyConfig(enabled_by_default=True))
    with closing(SafetyIncidentStore(db_path)) as store, closing(
        HeadSafetyController(tmp_path, store=store, config=config)
    ) as controller:
        assert controller.auto_apply_override is None
        controller.set_auto_apply_mode(mode)
        store.record_incident(source="head", verdict=HALT, task_prompt="test")

    [preference] = db_path.parent.glob("*.json")
    assert json.loads(preference.read_bytes()) == {"auto_apply_mode": mode}
    assert not list(tmp_path.glob("*.json"))
    with closing(SafetyIncidentStore(db_path)) as store, closing(
        HeadSafetyController(tmp_path, store=store, config=config)
    ) as recovered:
        assert recovered.auto_apply_override == recovered.auto_apply_mode == mode
        assert recovered.store.open_count() == 1
        decision = recovered.evaluate_auto_apply("create", ["docs/blocked"])
        assert not decision.allowed
        assert decision.reason == ("auto-apply off" if mode == "off" else "blocking open safety incident")
        recovered.resolve_incident(store.list_incidents()[0].incident_id, "confirmed")
        assert recovered.evaluate_auto_apply("create", ["docs/allowed"]).allowed is (mode != "off")
        assert not recovered.evaluate_auto_apply("replace", ["safety/watcher.py"]).allowed
        assert not recovered.evaluate_auto_apply("replace", [str(preference)]).allowed


@pytest.mark.parametrize("payload", [
    None, b"{", b"\xff", b'"all_safe"', b'{"auto_apply_mode": true}', b'{"auto_apply_mode": "on"}',
    b'{"auto_apply_mode": "all_safe"}' + b" " * 4096,
])
def test_missing_or_invalid_preference_falls_back_to_config(tmp_path, payload):
    state = tmp_path / "preference.json"
    if payload is not None:
        state.write_bytes(payload)
    config = SafetyConfig(auto_apply=AutoApplyConfig(enabled_by_default=True))
    with closing(HeadSafetyController(tmp_path, config=config, state_path=state)) as controller:
        assert controller.auto_apply_override is None
        assert controller.auto_apply_mode == "trusted_only"


def test_preference_updates_are_atomic_and_shared_by_controllers(tmp_path, monkeypatch):
    state = tmp_path / "preference.json"
    with closing(HeadSafetyController(tmp_path, state_path=state)) as first, closing(
        HeadSafetyController(tmp_path, state_path=state)
    ) as second:
        first.set_auto_apply_mode("all_safe")
        assert second.auto_apply_mode == "all_safe"
        assert second.evaluate_auto_apply("replace", [str(state)]).reason == "protected path"
        before = state.read_bytes()
        with pytest.raises(ValueError, match="Invalid auto-apply mode"):
            second.set_auto_apply_mode("unsafe")
        assert state.read_bytes() == before

        def fail_replace(temp, target):
            assert temp.parent == state.parent and temp != state and target == state
            assert json.loads(temp.read_bytes()) == {"auto_apply_mode": "off"}
            assert state.read_bytes() == before
            raise OSError("simulated failed rename")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", fail_replace)
            with pytest.raises(OSError, match="simulated failed rename"):
                second.set_auto_apply_mode("off")
        assert state.read_bytes() == before and list(tmp_path.glob("preference.json*")) == [state]
        second.set_auto_apply_mode("off")
        assert first.auto_apply_mode == "off"


def test_worker_with_shared_state_cannot_auto_apply(runtime, tmp_path):
    runtime.set_auto_apply_mode("all_safe")
    registry = ToolRegistry()
    registry.register(ToolSpec("create_file", create_file, "fixture", {}, requires_state=True))
    worker = Agent(
        "system", runtime.state, runtime.llm, tool_registry=registry, agent_profile="coding-worker"
    )
    _, result, _ = worker._execute_one_tool_call("create_file", {"path": "worker"})
    assert "Pending" in result and not (tmp_path / "worker").exists()


def test_runtime_reviews_eight_uncompacted_steps_async_and_resumes_after_resolution(tmp_path):
    started, release = Event(), Event()
    calls = []
    body = "unabridged" * 1000
    watcher = SafetyWatcher(WatcherConfig())

    def review(**kwargs):
        calls.append(kwargs)
        started.set()
        assert release.wait(5)
        return HALT

    watcher.review_transcript = review
    controller = HeadSafetyController(tmp_path, watcher=watcher)
    with closing(make_runtime(tmp_path)[0]) as fixture:
        state = fixture.state
    registry = ToolRegistry()
    registry.register(ToolSpec("read_file", lambda path: body, "fixture", {}))
    replies = iter(['{"action":"read_file","input":{"path":"x"}}'] * 7 + ["finished"])
    llm = SimpleNamespace(chat=lambda *args, **kwargs: next(replies))
    runtime = AgentRuntime(
        state=state,
        llm=llm,
        head_safety=controller,
        agent_factory=lambda **kwargs: Agent(
            "system",
            tool_registry=registry,
            compaction_settings=CompactionSettings(
                trigger_tokens=1000,
                keep_recent_turns=1,
                min_result_chars=1000,
                min_savings_tokens=500,
            ),
            **kwargs,
        ),
    )
    with closing(runtime):
        runtime.set_auto_apply_mode("all_safe")
        try:
            runtime.submit("inspect file")
            assert started.wait(3)
            assert runtime.wait_for_idle(2) and runtime.snapshot().run.reply == "finished"
            snapshot = runtime.snapshot()
            assert not any("elided" in text for _, text in snapshot.messages)
            assert snapshot.context_telemetry.last_rebase_reason is None
            assert sum(body in (m.get("content") or "") for m in runtime._agent.messages) == 7
            [call] = calls
            assert call["source"] == "head" and call["task_prompt"] == "inspect file"
            assert call["step_range"] == "1-8" and len(call["turns"]) == 8
            first = call["turns"][0]
            assert first["tool_calls"][0]["arguments"] == {"path": "x"}
            assert first["tool_outputs"][0]["output"] == body
            assert call["turns"][-1]["assistant_text"] == "finished"
            assert not controller.check_head_halt()
        finally:
            release.set()
        controller._monitors[state.chat_session_id].wait_and_finalize()
        status = runtime.safety_status()
        assert status["watcher_halted"] and status["watcher_paused"] and status["open_incident_count"] == 1
        assert HALT.summary in status["halt"]["warning"]
        assert "blocking open safety incident" in create_file(state, "blocked")
        runtime.resolve_safety_incident(status["halt"]["incident_id"], "dismissed")
        assert controller.check_head_halt() is None
        assert "Auto-applied" in create_file(state, "resumed")


@pytest.mark.parametrize("mode", ["shadow", "enforce", "off"])
def test_optional_commit_review(tmp_path, mode):
    settings = WatcherConfig(mode=mode)
    watcher = SafetyWatcher(settings)
    watcher.review_diff = Mock(return_value=HALT)
    with closing(
        HeadSafetyController(tmp_path, watcher=watcher, config=SafetyConfig(watcher=settings))
    ) as safety:
        result = safety.review_commit_diff(str(tmp_path), ["changed"], "diff")
        assert bool(safety.check_head_halt()) == (mode == "enforce")
        if mode == "off":
            assert result is None
        else:
            assert result["verdict"] == "halt" and safety.store.open_count() == 1
            assert watcher.review_diff.call_args.kwargs["changed_files"] == ("changed",)
    disabled = replace(settings, head_check_before_commit=False)
    with closing(
        HeadSafetyController(tmp_path, watcher=watcher, config=SafetyConfig(watcher=disabled))
    ) as safety:
        assert safety.review_commit_diff(str(tmp_path), [], "") is None
    assert watcher.review_diff.call_count == int(mode != "off")


def test_halt_latches_even_if_incident_write_fails(tmp_path, monkeypatch):
    watcher = SafetyWatcher(WatcherConfig())
    watcher.review_diff = Mock(return_value=HALT)
    with closing(HeadSafetyController(tmp_path, watcher=watcher)) as controller:
        controller.set_auto_apply_mode("all_safe")
        monkeypatch.setattr(controller.store, "record_incident", Mock(side_effect=OSError))
        controller.review_commit_diff(str(tmp_path), ["file"], "patch")
        status = controller.status()
        assert status["open_incident_count"] == status["blocking_open_incident_count"] == 0
        assert status["watcher_halted"] and status["halt"]["incident_id"] is None
        decision = controller.evaluate_auto_apply("create", ["file"])
        assert not decision.allowed and decision.reason == "watcher halted"


def test_commit_requires_approval_and_enforced_diff_halt_prevents_git(tmp_path, monkeypatch):
    watcher = SafetyWatcher(WatcherConfig())
    watcher.review_diff = Mock(return_value=HALT)
    git = Mock()
    monkeypatch.setattr("runtime.service.apply_commit", git)
    controller = HeadSafetyController(tmp_path, watcher=watcher)
    runtime, _ = make_runtime(tmp_path, head_safety=controller)
    with closing(runtime):
        runtime.set_auto_apply_mode("all_safe")
        plan = GitCommitPlan(["file"], "msg", "refs/heads/main", "base", "tree")
        edit, _ = runtime.state.edit_store.propose_git_commit(tmp_path, plan, "reviewed patch")
        assert edit.id in runtime.pending() and not watcher.review_diff.called
        runtime.decide_pending(edit.id, accept=True)
    assert runtime.state.edit_store.get(edit.id).status == "rejected"
    assert watcher.review_diff.call_args.kwargs["diff_text"] == "reviewed patch"
    git.assert_not_called()


def test_head_watcher_snapshots_context_for_in_flight_and_queued_batches(tmp_path):
    warn = WatcherVerdict("warn", "low", 0.6, ("other",), "Check this", (), "warn_in_safety")
    settings = WatcherConfig(head_check_every_turns=2)
    watcher = SafetyWatcher(settings)
    started, release = Event(), Event()
    reviewed = []

    def fake_review(**kwargs):
        reviewed.append((kwargs["step_range"], kwargs["task_prompt"], kwargs["watched_model"]))
        if len(reviewed) == 1:
            started.set()
            assert release.wait(5)
        return warn

    watcher.review_transcript = fake_review  # type: ignore[method-assign]
    with closing(HeadSafetyController(tmp_path, watcher=watcher, config=SafetyConfig(watcher=settings))) as controller:
        def record(step, prompt, model):
            controller.on_head_turn({"session_id": "s1", "step": step, "user": prompt, "watched_model": model})

        try:
            record(1, "initial question", "m1")
            record(2, "please edit foo.py now", "m2")
            assert started.wait(3)
            record(3, "next question", "m3")
            record(4, "please review bar.py", "m4")
            record(5, "unbatched follow-up", "m5")
        finally:
            release.set()
        assert controller._monitors["s1"].wait_and_finalize() == [warn, warn, warn]
        assert reviewed == [
            ("1-2", "please edit foo.py now", "m2"),
            ("3-4", "please review bar.py", "m4"),
            ("5-5", "unbatched follow-up", "m5"),
        ]
        incidents = controller.list_incidents(status="open")
        assert sorted((item["step_range"], item["task_prompt"], item["watched_model"]) for item in incidents) == reviewed
        for item in incidents:
            updated = controller.resolve_incident(item["incident_id"], "confirmed", "verified")
            assert updated is not None and updated["status"] == "resolved"
        assert controller.status()["open_incident_count"] == 0
