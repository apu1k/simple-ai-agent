"""End-to-end Sandbox tests against real linked Git worktrees."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from editing.sandbox_apply import (
    SandboxApplyError,
    apply_sandbox_apply,
    prepare_sandbox_apply,
)
from editing.sandbox_job import compute_preview, pin_git_revisions
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import PreviewError, parse_profile
from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.gate_b_stage import stage_workspace
from night_shifts.sandbox_merge import (
    merge_job_patches_in_memory,
    try_three_way_merge_patch,
)
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from tests._git_fixtures import init_repo, repoint_origin, template_git

pytestmark = [pytest.mark.slow, pytest.mark.integration]

_BASE = b"".join(f"line {i:02}\n".encode() for i in range(20))


def _git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                          timeout=15, env=env).stdout


def _write_pointer(pointer: Path, content: bytes) -> None:
    # Git for Windows sets FILE_ATTRIBUTE_HIDDEN on linked-worktree .git files,
    # which causes open(..., "wb") to raise PermissionError unless replaced.
    if pointer.exists():
        pointer.unlink()
    pointer.write_bytes(content)


def _edit(data, line, replacement):
    return data.replace(f"line {line:02}\n".encode(), replacement + b"\n")


def _profile(worktree, **settings):
    return canonical({"version": 1, "sources": [
        {"name": "code", "kind": "git", "path": str(worktree), "access": "writable", **settings},
    ]})


@dataclass(frozen=True)
class Worktree:
    main: Path
    root: Path
    admin: Path
    published: str
    local: str


def _build_linked_repos(root):
    main = root / "main"
    identity = ("Sandbox Fixture", "sandbox@example.invalid")
    published = init_repo(main, {"shared.txt": _BASE, "remove.txt": b"obsolete\n"},
                          message="Published base", identity=identity)
    template_git(main, "config", "user.name", identity[0])
    template_git(main, "config", "user.email", identity[1])
    template_git(main, "update-ref", "refs/remotes/origin/main", published)
    template_git(main, "switch", "-c", "sandbox-dev")
    (main / "local.txt").write_bytes(b"unpublished commit\n")
    template_git(main, "add", "local.txt")
    template_git(main, "commit", "-m", "Local worktree commit")
    local = template_git(main, "rev-parse", "HEAD").decode().strip()
    template_git(main, "switch", "main")
    template_git(root, "clone", "-c", "core.autocrlf=false", "-b", "sandbox-dev", str(main), str(root / "guest"))
    return published, local


@pytest.fixture(params=["absolute", "relative"])
def linked(tmp_path, request, git_templates):
    main = tmp_path / "main repository"
    published, local = git_templates.copy(_build_linked_repos, main=main)
    root = tmp_path / "linked checkout"
    _git(main, "worktree", "add", str(root), "sandbox-dev")
    admin = Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip())
    pointer = root / ".git"
    assert pointer.is_file()
    value = os.path.relpath(admin, root) if request.param == "relative" else admin.as_posix()
    _write_pointer(pointer, f"gitdir: {value}\n".encode())
    return Worktree(main, root, admin, published, local)


@pytest.mark.parametrize("published_only", [False, True])
def test_linked_preview_revision_pinning_and_staging(linked, tmp_path, published_only):
    ws = linked
    (ws.root / "shared.txt").write_bytes(b"ignored dirty working tree\n")
    (ws.root / "untracked.txt").write_bytes(b"not part of the commit\n")
    if published_only:
        upstream = "refs/remotes/origin/main"
        with pytest.raises(PreviewError, match="not proven reachable"):
            compute_preview(parse_profile(_profile(ws.root, upstream=upstream)))
        config = _profile(ws.root, revision=ws.published, upstream=upstream)
        expected_rev, expected_tip = ws.published, ws.published
    else:
        config = _profile(ws.root, allow_unpublished=True)
        expected_rev, expected_tip = ws.local, None
    profile = parse_profile(config)
    assert compute_preview(profile)["sources"][0]["revision"] == expected_rev
    pinned = pin_git_revisions(profile)
    assert pinned.sources[0].revision == expected_rev
    preview = build_preview(pinned)
    assert preview["sources"][0]["upstream_tip"] == expected_tip
    review_file = tmp_path / "preview.json"
    review_file.write_bytes(canonical(preview))
    destination = tmp_path / "stage"
    result = stage_workspace(pinned, review_file, preview["preview_sha256"], destination)
    assert result["manifest_sha256"] == preview["manifest_sha256"]
    code = destination / "workspace" / "code"
    assert (code / "shared.txt").read_bytes() == _BASE
    assert (code / "local.txt").exists() == (not published_only)
    assert not (code / ".git").exists() and not (code / "untracked.txt").exists()
    assert (ws.root / "shared.txt").read_bytes() == b"ignored dirty working tree\n"
    if published_only:
        # Stage rechecks the approved upstream tip even if ancestry still holds.
        _git(ws.main, "update-ref", upstream, ws.local)
        stale = tmp_path / "stale-stage"
        with pytest.raises(PreviewError, match="revision or cached upstream tip changed"):
            stage_workspace(pinned, review_file, preview["preview_sha256"], stale)
        assert not stale.exists()


def test_preview_and_stage_reject_malformed_linked_pointer(linked, tmp_path):
    profile = parse_profile(_profile(linked.root, allow_unpublished=True))
    preview = build_preview(profile)
    review_file = tmp_path / "preview.json"
    review_file.write_bytes(canonical(preview))
    pointer = linked.root / ".git"
    _write_pointer(pointer, pointer.read_bytes() + b"garbage\n")
    with pytest.raises(PreviewError, match="expected a single line"):
        compute_preview(profile)
    destination = tmp_path / "stage"
    with pytest.raises(PreviewError, match="expected a single line"):
        stage_workspace(profile, review_file, preview["preview_sha256"], destination)
    assert not destination.exists()


@pytest.fixture
def export(linked, tmp_path, monkeypatch):
    db = tmp_path / "queue.sqlite3"
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(db))
    queue = SandboxQueue(db)

    def enqueue(patch, *, untracked=None):
        entries = [
            {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
             "content_b64": base64.b64encode(data).decode()}
            for path, data in (untracked or {}).items()
        ]
        review = tmp_path / "review"
        digest = "1" * 64
        job = queue.enqueue(ApprovedSandboxJob(
            profile_json=_profile(linked.root, allow_unpublished=True).decode(),
            preview_sha256=digest,
            preview_summary_json=canonical({"sources": [{"name": "code", "revision": linked.local}]}).decode(),
            provider="fixture", model="fixture", task_prompt="Export changes", work_root=tmp_path / "work",
            review_dir=review,
        ))
        payload = {"source": "code", "kind": "git", "patch": patch.decode(),
                   "patch_sha256": hashlib.sha256(patch).hexdigest(), "untracked_files": entries}
        exported = {"sources": [payload], "total_exported_bytes": len(patch) + sum(entry["size"] for entry in entries)}
        write_review_bundle(review, job_id=job.job_id, preview_sha256=digest, manifest_sha256="2" * 64,
                            guest_hello={}, exported=exported, expected_sources={"code": "git"})
        queue.claim_next_job("fixture")
        queue.complete_job(job.job_id, "fixture", status="completed", cleanup_status="cleaned", session_status="completed")
        return job.job_id

    return enqueue


@pytest.fixture
def guest(linked, tmp_path, git_templates):
    # The actual sandbox exports a patch against a separate copy of the approved bytes.
    path = tmp_path / "guest"
    git_templates.copy(_build_linked_repos, guest=path)
    repoint_origin(path, linked.main)
    return path


@pytest.mark.parametrize("concurrent", [False, True])
def test_export_applies_patch_deletion_and_untracked_creation(linked, guest, export, concurrent):
    ws = linked
    (guest / "shared.txt").write_bytes(_edit(_BASE, 8, b"guest edit"))
    (guest / "remove.txt").unlink()
    patch = _git(guest, "diff", "--binary", "HEAD")
    job = export(patch, untracked={"nested/new.txt": b"new untracked file\n"})
    host = ws.root / "shared.txt"
    ours = _edit(_BASE, 5, b"host edit") if concurrent else _BASE
    if concurrent:
        host.write_bytes(ours)
        # The host commit moves independently of the export's recorded base.
        _git(ws.root, "commit", "--allow-empty", "-m", "Host HEAD moved")
        text_patch = _git(guest, "diff", "--binary", "HEAD", "--", "shared.txt")
        batch = merge_job_patches_in_memory(ws.root, [(job, ws.local, text_patch)])
        assert batch.ok and batch.used_three_way, batch.summary
        assert batch.merged_files == {"shared.txt": _edit(ours, 8, b"guest edit")}
    index = (ws.admin / "index").read_bytes()
    head = _git(ws.root, "rev-parse", "HEAD")
    main_index = (ws.main / ".git" / "index").read_bytes()
    target, plan, preview = prepare_sandbox_apply(job)
    assert target == ws.root
    assert ("3-way merged cleanly: shared.txt" in preview) == concurrent
    assert ("code:shared.txt has local uncommitted changes" in preview) == concurrent
    assert ("HEAD moved from" in preview) == concurrent
    assert "D code:remove.txt" in preview and "A code:nested/new.txt" in preview
    assert host.read_bytes() == ours and (ws.root / "remove.txt").exists()
    assert not (ws.root / "nested").exists()
    status, message = apply_sandbox_apply(plan)
    assert status == "applied", message
    assert host.read_bytes() == _edit(ours, 8, b"guest edit")
    assert not (ws.root / "remove.txt").exists()
    assert (ws.root / "nested" / "new.txt").read_bytes() == b"new untracked file\n"
    assert (ws.admin / "index").read_bytes() == index and _git(ws.root, "rev-parse", "HEAD") == head
    assert (ws.main / ".git" / "index").read_bytes() == main_index
    assert (ws.main / "shared.txt").read_bytes() == _BASE and (ws.main / "remove.txt").exists()


def test_overlapping_linked_worktree_edits_show_conflict_markers_without_writing(linked, guest, export):
    (guest / "shared.txt").write_bytes(_edit(_BASE, 8, b"guest edit"))
    patch = _git(guest, "diff", "--binary", "HEAD")
    job = export(patch, untracked={"new.txt": b"must not be written\n"})
    _, plan, _ = prepare_sandbox_apply(job)
    host = linked.root / "shared.txt"
    ours = _edit(_BASE, 8, b"host edit")
    host.write_bytes(ours)
    result = try_three_way_merge_patch(linked.root, patch, base_revision=linked.local)
    assert not result.ok and result.used_three_way
    [conflict] = result.conflicts
    assert conflict.path == "shared.txt"
    markers = "<<<<<<< ours\nhost edit\n||||||| base\nline 08\n=======\nguest edit\n>>>>>>> theirs"
    assert markers in conflict.conflict_text
    with pytest.raises(SandboxApplyError, match="Manual resolution required") as exc:
        prepare_sandbox_apply(job)
    status, report = apply_sandbox_apply(plan)
    assert status == "rejected" and markers in report and markers in str(exc.value)
    assert host.read_bytes() == ours and not (linked.root / "new.txt").exists()


def test_untracked_only_apply_revalidates_linked_git_metadata(linked, export):
    job = export(b"", untracked={"new.txt": b"untracked only\n"})
    _, plan, _ = prepare_sandbox_apply(job)
    pointer = linked.root / ".git"
    original = pointer.read_bytes()
    _write_pointer(pointer, original + b"garbage\n")
    with pytest.raises(SandboxApplyError, match="Unsafe Git checkout"):
        prepare_sandbox_apply(job)
    status, report = apply_sandbox_apply(plan)
    assert status == "rejected" and "Unsafe Git checkout" in report
    assert not (linked.root / "new.txt").exists()
    _write_pointer(pointer, original)
    assert apply_sandbox_apply(plan)[0] == "applied"
    assert (linked.root / "new.txt").read_bytes() == b"untracked only\n"


@pytest.mark.parametrize("path", [".git", "nested/.GiT/config"])
def test_linked_apply_rejects_patch_paths_in_git_metadata(linked, export, path):
    patch = (f"diff --git a/{path} b/{path}\nnew file mode 100644\n"
             f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+invalid destination\n").encode()
    job = export(patch)
    pointer = linked.root / ".git"
    before = pointer.read_bytes()
    with pytest.raises(SandboxApplyError, match="Unsafe or malformed paths"):
        prepare_sandbox_apply(job)
    result = try_three_way_merge_patch(linked.root, patch)
    assert not result.ok and "Unsafe or malformed paths" in result.summary
    assert pointer.read_bytes() == before and not (linked.root / "nested").exists()


@pytest.mark.parametrize("pattern", [".git", "**/.GiT/**", "!nested/.git/config"])
def test_profile_rejects_git_metadata_in_exclusions(tmp_path, pattern):
    with pytest.raises(PreviewError, match="invalid workspace pattern"):
        parse_profile(_profile(tmp_path, allow_unpublished=True, exclude=[pattern]))


def test_folder_preview_rejects_git_metadata(tmp_path):
    (tmp_path / "nested" / ".GiT").mkdir(parents=True)
    profile = parse_profile(canonical({"version": 1, "sources": [
        {"name": "data", "kind": "folder", "path": str(tmp_path)},
    ]}))
    with pytest.raises(PreviewError, match=r"reserved \.git path"):
        build_preview(profile)
