"""Restore chat-local paths without taking live runtime paths from storage."""

import json
from contextlib import closing

import pytest

from tests.runtime.conversation_helpers import make_manager
from tools.fs.read import cd


@pytest.mark.parametrize("use_checkpoint", [True, False], ids=["checkpoint", "history"])
def test_chats_restore_independent_locations(tmp_path, monkeypatch, use_checkpoint):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))
    old_install = tmp_path / "old-install"
    install = tmp_path / "live"
    data = tmp_path / "data"
    repo = tmp_path / "repo"
    worktree = repo / "nested-worktree"
    first_cwd = repo / "src"
    second_cwd = worktree / "tests"
    for path in (old_install, install, data, first_cwd, second_cwd):
        path.mkdir(parents=True)
    (repo / ".git").mkdir()
    (worktree / ".git").write_text("gitdir: ../.git/worktrees/nested\n", encoding="utf-8")

    with closing(make_manager(tmp_path, durable=True, installation_root=old_install, data_root=data)[0]) as manager:
        first = manager.default_chat_id
        second = manager.new_chat()
        manager.execute(first, "submit", {"text": "turn before changing directories"})
        assert manager.get(first).wait_for_idle(3)
        assert manager.execute(first, "change_directory", {"path": str(first_cwd)}) == f"Changed directory to: {first_cwd}"
        assert manager.get(first).state.workspace_root == repo
        assert manager.get(second).state.cwd == old_install
        second_runtime = manager.get(second)
        # Exercise the model-facing cd path as well as the manager's command.
        assert cd(second_runtime.state, str(repo)) == f"Changed directory to: {repo}"
        assert cd(second_runtime.state, "nested-worktree/tests") == f"Changed directory to: {second_cwd}"
        assert manager.storage.scope(second).load()["workspace_root"] == str(worktree)
        manager.execute(second, "submit", {"text": "turn after changing directories"})
        assert second_runtime.wait_for_idle(3)
        assert manager.execute(second, "load_chat", {"session_id": first}) == first
        assert manager.get(first).state.cwd == first_cwd
        assert manager.get(second).state.cwd == second_cwd
        first_checkpoint = manager.storage.scope(first).load()
        assert first_checkpoint["cwd"] == str(first_cwd)
        assert first_checkpoint["workspace_root"] == str(repo)
        assert "installation_root" not in first_checkpoint and "data_root" not in first_checkpoint
        turn = manager.load_original_turns(second)[-1]["state"]
        assert turn["cwd"] == str(second_cwd) and turn["workspace_root"] == str(worktree)
        # Older/foreign metadata cannot change the live backend's protected paths.
        manager.storage.scope(first).save(dict(first_checkpoint, installation_root=str(old_install), data_root=str(repo)))

    with closing(make_manager(tmp_path, durable=use_checkpoint, installation_root=install, data_root=data)[0]) as restored:
        for identity, cwd, workspace in ((first, first_cwd, repo), (second, second_cwd, worktree)):
            state = restored.get(identity).state
            assert (state.cwd, state.workspace_root) == (cwd, workspace)
            assert state.installation_root == state.edit_store.installation_root == install
            assert state.data_root == data
            assert state.chat_store.root == tmp_path / "history"


@pytest.mark.parametrize("durable", [True, False], ids=["checkpoint", "history"])
def test_deleted_location_falls_back_within_workspace_or_to_startup(tmp_path, monkeypatch, durable):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))
    live = tmp_path / "live"
    repo = tmp_path / "repo"
    child = repo / "removed"
    live.mkdir()
    child.mkdir(parents=True)
    (repo / ".git").mkdir()

    def reopen():
        return closing(make_manager(tmp_path, durable=durable, installation_root=live)[0])

    with reopen() as manager:
        identity = manager.default_chat_id
        manager.execute(identity, "change_directory", {"path": str(child)})
    child.rmdir()
    with reopen() as manager:
        runtime = manager.get(identity)
        assert runtime.state.cwd == runtime.state.workspace_root == repo
        assert any("Current directory was removed" in text for _, text in runtime.snapshot().messages)
    (repo / ".git").rmdir()
    repo.rmdir()
    with reopen() as manager:
        runtime = manager.get(identity)
        assert runtime.state.cwd == runtime.state.workspace_root == live
        assert any("Saved workspace is unavailable" in text for _, text in runtime.snapshot().messages)


def test_legacy_history_restores_last_turn_cwd_and_ignores_stale_live_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "incidents.sqlite3"))
    live = tmp_path / "live"
    data = tmp_path / "data"
    project = tmp_path / "project"
    for path in (live, data, project):
        path.mkdir()
    with closing(make_manager(tmp_path, installation_root=live, data_root=data)[0]) as manager:
        history = manager.history
        identity = history.new_session(manager.get(manager.default_chat_id).state)
        history.original_turns_path.write_text(json.dumps({
            "type": "turn", "session_id": identity, "turn_index": 1, "user": "old", "assistant_final": "answer",
            "state": {"cwd": str(project), "installation_root": str(project), "data_root": str(project)},
        }) + "\n", encoding="utf-8")
        state = manager.get(identity).state
        assert state.cwd == state.workspace_root == project
        assert state.installation_root == live and state.data_root == data
