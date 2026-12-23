"""Live-runtime isolation with disposable installs, workspaces and offline stores."""

import json
import os
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from core.tool_registry import ToolRegistry, ToolSpec
from night_shifts.sandbox_runner import default_queue_db_path
from runtime import bootstrap
from runtime.chat_store import ChatStore
from runtime.prompt import RUNTIME_CONTEXT_HEADER, build_system_prompt
from runtime.runtime_guard import RuntimeWriteError, _overlaps, require_runtime_write
from runtime.service import AgentRuntime
from runtime.state import AgentState, ModelConfig
from tests.runtime import test_git_commit_approval, test_sandbox_apply_approval
from tests.runtime_helpers import StubAgent
from tools.fs.edit import create_file, propose_file_edit, propose_file_replace
from tools.fs.ops import copy_file, create_folder, delete_path, move_file
from tools.knowledge.config import load_knowledge_config
from tools.knowledge.memory_store import MemoryStore, memory_path
from tools.knowledge.memory_tools import (
    memory_forget,
    memory_list,
    memory_save,
    memory_update,
)
from tools.knowledge.tool import knowledge_search
from tools.system.git_commit import propose_git_commit
from tools.system.sandbox import propose_sandbox_apply

PROTECTED = "Live runtime is protected"
git = test_git_commit_approval.git
repositories = test_git_commit_approval.repositories
sandbox_workspace = test_sandbox_apply_approval.workspace


@pytest.fixture
def roots(tmp_path):
    live = tmp_path / "deployment" / "app"
    dev = tmp_path / "dev"
    data = tmp_path / "data"
    for path in (live, dev, data):
        path.mkdir(parents=True)
    (live / "existing.txt").write_text("before", encoding="utf-8")
    (dev / "existing.txt").write_text("dev", encoding="utf-8")
    return SimpleNamespace(live=live, dev=dev, data=data)


@pytest.fixture
def model():
    return ModelConfig(
        provider_key="fixture", provider_label="Fixture", model="offline", api_key=None,
        base_url=None, api_type="chat_completions",
    )


@pytest.fixture
def open_runtime(tmp_path, monkeypatch, model, roots):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # Git's disposable index/object store.

    def start(installation_root, **options):
        state = AgentState(
            cwd=roots.dev, installation_root=installation_root, data_root=roots.data, model_config=model,
            chat_store=ChatStore(roots.data / ".agent_chat_history"),
        )
        llm = SimpleNamespace(supports_native_tools=False)
        agent = StubAgent(state, llm)
        return AgentRuntime(state=state, llm=llm, agent_factory=agent.bind, **options)

    return start


def test_sandbox_queue_production_default_is_unchanged(monkeypatch):
    monkeypatch.delenv("AI_AGENT_SANDBOX_QUEUE_DB")
    assert default_queue_db_path() == Path(r"D:\NightShift\sandbox_queue.sqlite3").resolve()


def test_provider_configuration_stays_offline_in_subprocess(monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_AI_STUDIO_API_KEY"):
        monkeypatch.setenv(name, "simulated-host-key")
    result = subprocess.run(
        [sys.executable, "-c", (
            "from llm.providers import PROVIDERS; "
            "assert PROVIDERS['openai'].label == 'Offline OpenAI fixture'; "
            "assert all(not p.api_key and not p.base_url for p in PROVIDERS.values())"
        )],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_bootstrap_pins_live_paths_for_standalone_and_managed_runtime(tmp_path, roots, model, monkeypatch):
    monkeypatch.chdir(roots.dev)
    monkeypatch.setattr(bootstrap, "PROJECT_ROOT", roots.live)
    monkeypatch.setattr(bootstrap, "OPERATIONAL_DATABASE", tmp_path / "operations.sqlite3")
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))
    provider = SimpleNamespace(default_model=model.model)
    monkeypatch.setattr(bootstrap, "_startup_provider", lambda: provider)
    monkeypatch.setitem(bootstrap.PROVIDERS, model.provider_key, provider)
    monkeypatch.setattr(bootstrap, "initialize_tools", lambda: None)
    monkeypatch.setattr(bootstrap, "build_profile_registry", lambda _: ToolRegistry())
    monkeypatch.setattr(bootstrap, "build_model_config_and_client", lambda *_: (model, SimpleNamespace()))
    warmed = []
    monkeypatch.setattr("tools.knowledge.runtime.start_embedding_warmup", lambda *, data_root: warmed.append(data_root))

    with closing(bootstrap.create_default_runtime()) as runtime, closing(
        bootstrap.create_conversation_manager(durable=False),
    ) as manager:
        managed = manager.get(manager.default_chat_id)
        for state in (runtime.state, managed.state):
            assert state.installation_root == state.data_root == roots.live
            assert state.workspace_root == state.cwd == roots.dev
            assert state.chat_store.root == roots.live / ".agent_chat_history"
        nested = roots.dev / "subdir"
        nested.mkdir()
        managed.change_directory(str(nested))
        clone = manager.get(manager.new_chat(source_id=manager.default_chat_id)).state
        assert clone.cwd == nested and clone.workspace_root == roots.dev
        assert clone.installation_root == clone.data_root == roots.live
        assert PROTECTED in create_file(clone, str(roots.live / "new.txt"))
    assert warmed == [roots.live, roots.live]

    standalone = AgentState(cwd=roots.dev, model_config=model)
    assert standalone.installation_root is standalone.data_root is None
    assert standalone.workspace_root == roots.dev


def test_memory_knowledge_and_replay_use_data_root_after_cd(open_runtime, roots, monkeypatch):
    config_dir = roots.data / "config"
    caps = config_dir / "capabilities"
    caps.mkdir(parents=True)
    (config_dir / "knowledge.yaml").write_text(
        "synthesis: {enabled: false}\nqdrant: {enabled: false, local_path: data/vectors}\n", encoding="utf-8",
    )
    (caps / "memory.yaml").write_text(
        "id: search.long_term_memory\nname: Live Memory Fixture\ndescription: Search saved memory\ntags: [memory]\n"
        "handler: tools.knowledge.capabilities.local.SearchLongTermMemoryCapability\n", encoding="utf-8",
    )
    (roots.dev / "config").mkdir()
    (roots.dev / "config" / "knowledge.yaml").write_text("synthesis: {enabled: true}\n", encoding="utf-8")
    MemoryStore(roots.dev).save("alpaca workspace decoy", "fact", pinned=True)
    decoy = memory_path(roots.dev).read_bytes()
    syncs = []
    monkeypatch.setattr(
        "tools.knowledge.runtime.schedule_memory_sync",
        lambda path, *ids, data_root: syncs.append((path, ids, data_root)),
    )
    registry = ToolRegistry()
    registry.register(ToolSpec("memory_save", memory_save, "Store memory", {}))

    with closing(open_runtime(roots.live)) as runtime:
        runtime.initialize()
        state = runtime.state
        state.cwd = roots.live
        identity = json.loads(memory_save(state, "alpaca initial preference", pinned=True))["id"]
        runtime.change_directory(str(roots.dev))
        assert state.workspace_root == state.cwd == roots.dev
        assert state.installation_root == roots.live and state.data_root == roots.data
        assert json.loads(memory_list(state))["memories"][0]["id"] == identity
        assert json.loads(memory_update(state, identity, content="alpaca durable preference"))["status"] == "updated"
        after_switch = json.loads(memory_save(state, "alpaca supplemental fact"))["id"]

        result = json.loads(knowledge_search(state, "alpaca", sources="memory"))
        assert result["synthesis_disabled"] is True
        assert result["selected_capabilities"][0]["name"] == "Live Memory Fixture"
        assert {item["metadata"]["id"] for item in result["evidence"]} == {
            identity, after_switch,
        }
        assert load_knowledge_config(data_root=state.data_root).qdrant.local_path == roots.data / "data/vectors"

        normal = build_system_prompt(state, tool_registry=registry)
        assert normal.startswith(RUNTIME_CONTEXT_HEADER) and str(roots.dev) in normal
        runtime.llm.local_replay_configured = True
        fresh_agent = bootstrap.create_agent(state=state, llm=runtime.llm, tool_registry=registry)
        runtime._agent.registry = registry
        replay = runtime._system_prompt(runtime.llm)
        assert fresh_agent.messages[0]["content"] == replay
        assert not replay.startswith(RUNTIME_CONTEXT_HEADER)
        for prompt in (normal, replay):
            assert "alpaca durable preference" in prompt and "workspace decoy" not in prompt

        assert json.loads(memory_forget(state, identity))["status"] == "forgotten"
        assert [item["id"] for item in json.loads(memory_list(state))["memories"]] == [after_switch]
        assert "alpaca durable preference" not in knowledge_search(state, "alpaca", sources="memory")
    assert syncs == [(memory_path(roots.data), (item,), roots.data)
                     for item in (identity, identity, after_switch, identity)]
    assert not memory_path(roots.live).exists()
    assert memory_path(roots.dev).read_bytes() == decoy


def _mutate(state, roots, surface):
    live, dev = roots.live, roots.dev
    target = str(live / "existing.txt")
    match surface:
        case "edit":
            return propose_file_edit(state, target, [{"find": "before", "replace": "after"}])
        case "replace":
            return propose_file_replace(state, target, "after")
        case "create":
            return create_file(state, str(live / "new.txt"), "new")
        case "move-source":
            return move_file(state, target, "moved.txt")
        case "move-destination":
            return move_file(state, "existing.txt", target, force=True)
        case "copy-destination":
            return copy_file(state, "existing.txt", target, force=True)
        case "delete":
            return delete_path(state, target, force=True)
        case "delete-root":
            return delete_path(state, str(live), recursive=True, force=True)
        case "delete-ancestor":
            return delete_path(state, str(live.parent), recursive=True, force=True)
        case "move-ancestor":
            return move_file(state, str(live.parent), "moved-ancestor")
        case "overwrite-ancestor":
            return move_file(state, str(dev / "existing.txt"), str(live.parent), force=True)
        case "mkdir":
            return create_folder(state, str(live / "new/subdir"))
        case _:
            raise AssertionError(surface)


@pytest.mark.parametrize("surface", [
    "edit", "replace", "create", "move-source", "move-destination", "copy-destination", "delete",
    "delete-root", "delete-ancestor", "move-ancestor", "overwrite-ancestor", "mkdir",
])
def test_fs_guard_at_proposal_and_when_approving_old_proposals(tmp_path, roots, open_runtime, surface):
    db = tmp_path / "runtime.sqlite3"
    with closing(open_runtime(roots.live, persistence_path=db)) as runtime:
        assert PROTECTED in _mutate(runtime.state, roots, surface)
        assert not runtime.pending()
    if surface != "mkdir":  # mkdir is immediate and has no approval record.
        with closing(open_runtime(None, persistence_path=db)) as prior:
            assert "Pending" in _mutate(prior.state, roots, surface)
            [identity] = prior.pending()
        with closing(open_runtime(roots.live, persistence_path=db)) as runtime:
            with pytest.raises(RuntimeWriteError, match=PROTECTED):
                runtime.decide_pending(identity, accept=True)
            assert runtime.state.edit_store.get(identity).status == "rejected"
            assert not runtime.pending()
            assert any(PROTECTED in msg for _, msg in runtime.snapshot().messages)
    assert sorted(p.name for p in roots.live.iterdir()) == ["existing.txt"]
    assert (roots.live / "existing.txt").read_text(encoding="utf-8") == "before"
    assert sorted(p.name for p in roots.dev.iterdir()) == ["existing.txt"]
    assert (roots.dev / "existing.txt").read_text(encoding="utf-8") == "dev"


def test_workspace_writes_still_work(open_runtime, roots):
    with closing(open_runtime(roots.live)) as runtime:
        state = runtime.state
        assert "Directory ready" in create_folder(state, "new/folder")
        assert (roots.dev / "new/folder").is_dir()
        for proposal, args in (
            (create_file, ("new/a.txt", "initial")),
            (propose_file_edit, ("new/a.txt", [{"find": "initial", "replace": "edited"}])),
            (propose_file_replace, ("new/a.txt", "replaced")),
            (move_file, ("new/a.txt", "new/b.txt")),
            (copy_file, ("new/b.txt", "new/folder/copied.txt")),
            (delete_path, ("new/b.txt",)),
            (copy_file, (str(roots.live / "existing.txt"), "read-from-install.txt")),
        ):
            assert "Pending" in proposal(state, *args)
            [identity] = runtime.pending()
            assert "Applied" in runtime.decide_pending(identity, accept=True)
        assert (roots.dev / "new/folder/copied.txt").read_text(encoding="utf-8") == "replaced"
        assert not (roots.dev / "new/a.txt").exists() and not (roots.dev / "new/b.txt").exists()
        assert (roots.dev / "read-from-install.txt").read_text(encoding="utf-8") == "before"


def _directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Windows does not always grant symlink creation; junctions also need protection.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def test_guard_uses_both_lexical_and_resolved_paths(open_runtime, roots):
    _directory_link(roots.dev / "into-live", roots.live)
    _directory_link(roots.live / "out-of-live", roots.dev)
    with closing(open_runtime(roots.live)) as runtime:
        assert PROTECTED in create_file(runtime.state, "into-live/new.txt")
        assert PROTECTED in create_folder(runtime.state, "into-live/new-dir")
        assert PROTECTED in create_file(runtime.state, str(roots.live / "out-of-live" / "new.txt"))
        assert not runtime.pending()
    assert not any((root / name).exists() for root in (roots.live, roots.dev) for name in ("new.txt", "new-dir"))


def test_guard_compares_path_components_including_windows_case(roots):
    with pytest.raises(RuntimeWriteError, match=PROTECTED):
        require_runtime_write(roots.live / ".." / "app" / "existing.txt", roots.live)
    require_runtime_write(roots.live.with_name("app-other") / "file", roots.live, include_ancestors=True)
    require_runtime_write(roots.live.parent, roots.live)
    root = PureWindowsPath(r"C:\Deploy\App")
    assert _overlaps(PureWindowsPath(r"c:\DEPLOY\app\file"), root, include_ancestors=False)
    assert _overlaps(PureWindowsPath(r"c:\DEPLOY\APP"), root, include_ancestors=False)
    assert _overlaps(PureWindowsPath(r"c:\deploy"), root, include_ancestors=True)
    assert not _overlaps(PureWindowsPath(r"c:\deploy\appen"), root, include_ancestors=True)
    assert not _overlaps(PureWindowsPath(r"D:\deploy\app"), root, include_ancestors=True)


def test_approval_rechecks_directory_retargeted_after_proposal(open_runtime, roots):
    directory = roots.dev / "target"
    directory.mkdir()
    with closing(open_runtime(roots.live)) as runtime:
        assert "Pending" in create_file(runtime.state, "target/new.txt", "denied")
        [identity] = runtime.pending()
        directory.rmdir()
        _directory_link(directory, roots.live)
        with pytest.raises(RuntimeWriteError, match=PROTECTED):
            runtime.decide_pending(identity, accept=True)
        assert runtime.state.edit_store.get(identity).status == "rejected"
    assert not (roots.live / "new.txt").exists()


def test_head_auto_apply_cannot_bypass_protection(open_runtime, roots, monkeypatch):
    directory = roots.dev / "target"
    directory.mkdir()
    with closing(open_runtime(roots.live)) as runtime:
        runtime.set_auto_apply_mode("all_safe")
        assert "Auto-applied" in create_file(runtime.state, "allowed.txt", "allowed")
        assert PROTECTED in create_file(runtime.state, str(roots.live / "denied.txt"))
        controller = runtime.head_safety
        decision = controller.evaluate_auto_apply("create", [str(roots.live / "denied.txt")])
        assert not decision.allowed and PROTECTED in decision.reason
        evaluate = controller.evaluate_auto_apply

        def retarget_after_evaluation(*args, **kwargs):
            decision = evaluate(*args, **kwargs)
            assert decision.allowed
            directory.rmdir()
            _directory_link(directory, roots.live)
            return decision

        monkeypatch.setattr(controller, "evaluate_auto_apply", retarget_after_evaluation)
        output = create_file(runtime.state, "target/denied.txt", "denied")
        assert "Auto-apply failed" in output and PROTECTED in output
        assert runtime.state.edit_store.get(2).status == "rejected"
    assert (roots.dev / "allowed.txt").read_text(encoding="utf-8") == "allowed"
    assert not (roots.live / "denied.txt").exists()


@pytest.mark.slow
@pytest.mark.integration
def test_git_commit_guard_at_proposal_and_approval(tmp_path, open_runtime, repositories):
    repo, remote = repositories
    installation = repo
    base = git(repo, "rev-parse", "HEAD")
    (repo / "selected.txt").write_bytes(b"reviewed\n")
    db = tmp_path / "runtime.sqlite3"

    def propose(runtime):
        return propose_git_commit(runtime.state, str(repo), ["selected.txt"], "Reviewed change")

    with closing(open_runtime(installation, persistence_path=db)) as runtime:
        assert PROTECTED in propose(runtime)
        assert not runtime.pending()
    with closing(open_runtime(None, persistence_path=db)) as prior:
        assert "Pending Git" in propose(prior)
        [identity] = prior.pending()
    with closing(open_runtime(installation, persistence_path=db)) as runtime:
        assert "accepted" in runtime.decide_pending(identity, accept=True)
    assert runtime.state.edit_store.get(identity).status == "rejected"
    assert any(PROTECTED in msg for _, msg in runtime.snapshot().messages)
    assert git(repo, "rev-parse", "HEAD") == git(remote, "rev-parse", "main") == base
    assert git(repo, "diff", "--cached") == ""


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.parametrize("kinds", [("code",), ("code", "docs"), ("docs", "code")])
def test_sandbox_guard_checks_each_selected_source_before_any_write(tmp_path, open_runtime, sandbox_workspace, kinds):
    ws = sandbox_workspace
    installation = ws.repo if kinds[-1] == "code" else ws.docs
    job = ws.export(kinds=kinds)
    db = tmp_path / "runtime.sqlite3"
    with closing(open_runtime(installation, persistence_path=db)) as runtime:
        assert PROTECTED in propose_sandbox_apply(runtime.state, job)
        assert not runtime.pending()
    with closing(open_runtime(None, persistence_path=db)) as prior:
        assert "Pending (F9)" in propose_sandbox_apply(prior.state, job)
        [identity] = prior.pending()
    with closing(open_runtime(installation, persistence_path=db)) as runtime:
        assert "accepted" in runtime.decide_pending(identity, accept=True)
    assert runtime.state.edit_store.get(identity).status == "rejected"
    assert any(PROTECTED in msg for _, msg in runtime.snapshot().messages)
    assert (ws.repo / "a.txt").read_bytes() == (ws.repo / "b.txt").read_bytes() == b"original\n"
    assert not (ws.repo / "new.bin").exists()
    assert (ws.docs / "guide.md").read_bytes() == b"old guide\n" and (ws.docs / "obsolete.md").exists()


@pytest.mark.slow
@pytest.mark.integration
def test_workspace_git_commit_and_sandbox_apply_still_work(open_runtime, roots, repositories, sandbox_workspace):
    repo, remote = repositories
    ws = sandbox_workspace
    (repo / "selected.txt").write_bytes(b"reviewed\n")
    base = git(repo, "rev-parse", "HEAD")
    job = ws.export(kinds=("code", "docs"))
    with closing(open_runtime(roots.live)) as runtime:
        state = runtime.state
        assert "Pending Git" in propose_git_commit(state, str(repo), ["selected.txt"], "Reviewed change")
        [commit_id] = runtime.pending()
        assert "accepted" in runtime.decide_pending(commit_id, accept=True)
        assert "Pending (F9)" in propose_sandbox_apply(state, job)
        [apply_id] = runtime.pending()
        assert "accepted" in runtime.decide_pending(apply_id, accept=True)
    for identity in (commit_id, apply_id):
        assert state.edit_store.get(identity).status == "applied", runtime.snapshot().messages
    tip = git(repo, "rev-parse", "HEAD")
    assert tip != base and git(remote, "rev-parse", "main") == base
    assert git(repo, "show", "HEAD:selected.txt") == "reviewed"
    assert (ws.repo / "a.txt").read_bytes() == b"sandbox version\n"
    assert (ws.docs / "guide.md").read_bytes() == b"new docs\n"
    assert not (ws.docs / "obsolete.md").exists()
    assert (roots.live / "existing.txt").read_text(encoding="utf-8") == "before"
