"""Exercise F9 promotion using real scratch Git checkouts and an injected launcher."""
import subprocess
from contextlib import closing
from unittest.mock import Mock
from uuid import uuid4

import pytest

from editing.git_commit import GitError
from editing.runtime_promote import prepare_runtime_promote
from runtime.reload import RuntimeReloadError
from runtime.tool_profiles import AgentProfile, profile_tool_names
from tests._git_fixtures import git_commit_fast, init_repo, repoint_origin, template_git
from tests.runtime.test_restart import client_for
from tests.runtime_helpers import make_runtime
from tools.system.runtime_promote import propose_runtime_promote

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if not check:
        return result.returncode
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


_IDENTITY = ("Test", "test@example.invalid")


def commit(repo, message, *, run_git=git):
    run_git(repo, "add", "--all")
    git_commit_fast(repo, message, identity=_IDENTITY, run_git=run_git)
    out = run_git(repo, "rev-parse", "HEAD")
    return out.decode().strip() if isinstance(out, bytes) else out


def _build_checkouts(root, mode):
    live = root / "live"
    files = dict.fromkeys(("runtime/__init__.py", "runtime/server.py", "adapters/__init__.py",
                           "adapters/textual/__init__.py", "adapters/textual/app.py"), b"")
    base = init_repo(live, files, message="Live base", autocrlf=None, identity=_IDENTITY)
    source = live
    if mode == "clone":
        # Only the linked variant should have the candidate objects in the live repo.
        source = root / "source"
        template_git(root, "clone", "--no-local", str(live), str(source))
    template_git(source, "switch", "-c", "candidate")
    (source / "runtime/server.py").write_text("VERSION = 2\n", encoding="utf-8")
    commit(source, "Update backend", run_git=template_git)
    intermediate = template_git(source, "rev-parse", "HEAD").decode().strip()
    (source / "adapters/textual/app.py").write_text("VERSION = 2\n", encoding="utf-8")
    commit(source, "Update Textual", run_git=template_git)
    candidate = template_git(source, "rev-parse", "HEAD").decode().strip()
    if mode == "worktree":
        template_git(live, "switch", "main")
    return base, intermediate, candidate


@pytest.fixture(params=["worktree", "clone"])
def checkouts(tmp_path, request, git_templates):
    live = tmp_path / "live installation"
    source = tmp_path / "dev workspace"
    if request.param == "worktree":
        oids = git_templates.copy(_build_checkouts, "worktree", live=live)
        git(live, "worktree", "add", str(source), "candidate")
    else:
        oids = git_templates.copy(_build_checkouts, "clone", live=live, source=source)
        repoint_origin(source, live)
    return live, source, *oids


@pytest.fixture
def runtime(tmp_path, checkouts):
    live, source, *_ = checkouts
    with closing(make_runtime(tmp_path / "chat-data")[0]) as instance:
        instance.state.edit_store.installation_root = instance.state.installation_root = live
        instance.state.workspace_root = source
        yield instance


def propose(runtime, **arguments):
    result = propose_runtime_promote(runtime.state, **arguments)
    assert "Review and approve in Pending (F9)" in result, result
    return next(iter(runtime.pending().values()))


def wait_for_decision(runtime, edit):
    with runtime._condition:
        assert runtime._condition.wait_for(lambda: runtime._runtime_promote_worker is None, timeout=20)
        return runtime.state.edit_store.get(edit.id).status


def test_review_card_and_remote_decision_bind_exact_oids(runtime, checkouts, monkeypatch):
    live, source, base, intermediate, candidate = checkouts
    object_before = git(live, "cat-file", "-e", candidate, check=False)
    refs_before = git(live, "show-ref")
    launcher = Mock(return_value="Controller launched (not yet promoted)")
    monkeypatch.setattr("runtime._service_pending.launch_runtime_promote", launcher)
    edit = propose(runtime)  # defaults to workspace_root, not cwd
    with client_for(runtime) as client:
        frame = client.get("/v1/snapshot").json()
        card, = frame["pending"]
        assert card["kind"] == "runtime_promote"
        assert card["path"] == str(live)
        for text in ("LIVE RUNTIME PROMOTION", str(source), "Target branch: main", "Source branch: candidate",
                     f"Current main OID (base_oid): {base}", f"Candidate OID (candidate_oid): {candidate}",
                     f"Commits ({base}..{candidate})", f"{intermediate} Update backend", f"{candidate} Update Textual",
                     "Diffstat:", "runtime/server.py", "adapters/textual/app.py", "2 files changed",
                     "Import smoke check: PASSED", "Remote push: NO"):
            assert text in card["diff"]

        def decide(revision):
            return client.post("/v1/commands", json={
                "request_id": uuid4().hex, "server_id": frame["server_id"], "operation": "decide_pending",
                "arguments": {"identity": edit.id, "accept": True, "revision": revision},
            })

        assert decide("0" * 64).status_code == 409
        launcher.assert_not_called()
        response = decide(card["revision"])
        assert response.status_code == 200, response.text
        assert "accepted" in response.json()["result"]
        assert wait_for_decision(runtime, edit) == "applied"
        assert decide(card["revision"]).status_code == 409
        launcher.assert_called_once_with(edit.runtime_promote)
    assert git(live, "rev-parse", "HEAD") == base
    assert git(live, "show-ref") == refs_before
    assert git(live, "cat-file", "-e", candidate, check=False) == object_before
    assert not git(live, "status", "--porcelain")
    assert not git(source, "status", "--porcelain")


def test_head_only_and_no_auto_apply(runtime, monkeypatch):
    for profile in AgentProfile:
        assert ("propose_runtime_promote" in profile_tool_names(profile)) == (profile is AgentProfile.HEAD)
    launcher = Mock()
    monkeypatch.setattr("runtime._service_pending.launch_runtime_promote", launcher)
    edit = propose(runtime)
    with pytest.raises(ValueError, match="F9"):
        runtime.state.edit_store.approve(edit.id)
    with pytest.raises(PermissionError, match="approval-capable"):
        runtime.decide_pending(edit.id, accept=True)
    with pytest.raises(PermissionError, match="approval-capable"):
        runtime.decide_pending(edit.id, accept=True, client_id=runtime.attach_client())
    assert "Rejected live runtime promotion" in runtime.decide_pending(edit.id, accept=False)
    launcher.assert_not_called()


@pytest.mark.parametrize("side", ["live", "source"])
@pytest.mark.parametrize("dirt", ["untracked", "unstaged", "staged", "hidden"])
def test_rejects_dirty_checkouts(checkouts, side, dirt):
    live, source, *_ = checkouts
    repo = live if side == "live" else source
    if dirt == "untracked":
        (repo / "untracked.txt").touch()
        git(repo, "config", "status.showUntrackedFiles", "no")
    else:
        path = "runtime/server.py"
        if dirt == "hidden":
            git(repo, "update-index", "--assume-unchanged", path)
        (repo / path).write_text("DIRTY = True\n", encoding="utf-8")
        if dirt == "staged":
            git(repo, "add", path)
    with pytest.raises(GitError, match=f"{'Installation' if side == 'live' else 'Source'} checkout is not clean"):
        prepare_runtime_promote(live, source)


@pytest.mark.parametrize("problem,match", [
    ("same-checkout", "different from installation_root"), ("identical", "identical OIDs"),
    ("diverged", "not a strict fast-forward"), ("detached-live", "not detached"), ("wrong-branch", "target branch"),
    ("broken-import", "Python import smoke check failed"),
])
def test_rejects_invalid_proposal(checkouts, problem, match):
    live, source, base, *_ = checkouts
    if problem == "same-checkout":
        source = live / "runtime"  # resolves to the same checkout, even with a different input path
    elif problem == "identical":
        git(source, "reset", "--hard", base)
    elif problem == "diverged":
        git(source, "reset", "--hard", base)
        (source / "source.txt").touch()
        commit(source, "Source-only change")
        (live / "live.txt").touch()
        commit(live, "Live-only change")
    elif problem == "detached-live":
        git(live, "switch", "--detach")
    elif problem == "wrong-branch":
        git(live, "switch", "-c", "other")
    else:
        (source / "runtime/server.py").write_text("raise ImportError('fixture failure')\n", encoding="utf-8")
        commit(source, "Broken backend")
    with pytest.raises((GitError, RuntimeReloadError), match=match):
        prepare_runtime_promote(live, source)


def test_explicit_source_custom_target_and_detached_candidate(runtime, checkouts):
    live, source, *_, candidate = checkouts
    git(live, "switch", "-c", "production")
    git(source, "switch", "--detach")
    edit = propose(runtime, source_repo_path=str(source / "runtime"), target_branch="production")
    assert edit.runtime_promote.source_repo_path == str(source)
    assert edit.runtime_promote.target_branch == "production"
    assert edit.runtime_promote.candidate_oid == candidate
    assert "Source branch: (detached HEAD)" in edit.diff


@pytest.mark.parametrize("drift,match", [
    ("base", "base OID changed"), ("candidate", "candidate OID changed"),
    ("branch", "must be on target branch"), ("live-dirty", "Installation checkout is not clean"),
    ("source-dirty", "Source checkout is not clean"), ("imports", "import check no longer passes"),
])
def test_approval_revalidates_before_launcher(runtime, checkouts, monkeypatch, drift, match):
    live, source, *_, intermediate, candidate = checkouts
    launcher = Mock()
    monkeypatch.setattr("runtime._service_pending.launch_runtime_promote", launcher)
    edit = propose(runtime)
    if drift == "base":
        (live / "new.txt").touch()
        commit(live, "Advance live branch")
    elif drift == "candidate":
        git(source, "reset", "--hard", intermediate)
    elif drift == "branch":
        git(live, "switch", "-c", "other")
    elif drift == "imports":
        monkeypatch.setattr("editing.runtime_promote._check_python_imports",
                            Mock(side_effect=RuntimeReloadError(match)))
    else:
        ((live if drift == "live-dirty" else source) / "drift.txt").touch()
    assert "accepted" in runtime.decide_pending(edit.id, accept=True, client_id=runtime.attach_client(can_approve=True))
    assert wait_for_decision(runtime, edit) == "rejected"
    assert any("Rejected:" in message and match in message for _, message in runtime.snapshot().messages)
    assert edit.runtime_promote.candidate_oid == candidate
    launcher.assert_not_called()
