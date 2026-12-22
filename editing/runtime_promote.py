"""Read-only Git review and exact-OID revalidation for live promotion."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from editing.git_commit import (
    GitError,
    _git,
    _is_ancestor,
    _repo_dirs,
    _repo_ready,
    _visible,
)
from editing.model import RuntimePromotePlan
from runtime.reload import _check_python_imports

_OID = re.compile(r"[0-9a-f]{40}")


def _checkout(location: Path | None, label: str) -> Path:
    if location is None:
        raise GitError(f"No {label.lower()} checkout is configured")
    try:
        return _repo_dirs(location)[0]
    except (GitError, OSError, RuntimeError, ValueError) as exc:
        raise GitError(f"{label} path is not an accessible Git checkout: {location}") from exc


def _clean_head(repo: Path, label: str) -> str:
    _repo_ready(*_repo_dirs(repo))
    if (_git(repo, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
            or re.search(rb"^[a-zS] ", _git(repo, "ls-files", "-v"), re.MULTILINE)):
        raise GitError(f"{label} checkout is not clean (or its index hides changes): {repo}")
    oid = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    if not _OID.fullmatch(oid):
        raise GitError(f"{label} HEAD must be a 40-character commit OID")
    return oid


def _branch_ref(repo: Path) -> str:
    # Unlike `symbolic-ref`, this succeeds for a detached source checkout.
    return _git(repo, "rev-parse", "--symbolic-full-name", "HEAD").decode("utf-8", "replace").strip()


def _inspect(installation_root: Path | None, source_path: Path, target_branch: str,
             *, expected: RuntimePromotePlan | None = None) -> RuntimePromotePlan:
    target = _checkout(installation_root, "Installation")
    if installation_root is None or target != installation_root.resolve():
        raise GitError("Installation root must be the top-level Git checkout")
    source = _checkout(source_path, "Source")
    if source.samefile(target):
        raise GitError("Source checkout must be different from installation_root")
    if expected is not None and (target != Path(expected.installation_root) or source != source_path):
        raise GitError("Source or installation checkout path changed since review")
    if not target_branch or target_branch.startswith("-") or _branch_ref(target) != f"refs/heads/{target_branch}":
        raise GitError(f"Installation must be on target branch {target_branch!r}, not detached")
    base = _clean_head(target, "Installation")
    candidate = _clean_head(source, "Source")
    if expected is not None:
        if base != expected.base_oid:
            raise GitError("Installation base OID changed since review")
        if candidate != expected.candidate_oid:
            raise GitError("Source candidate OID changed since review")
    if base == candidate:
        raise GitError("Installation and candidate have identical OIDs; nothing to promote")
    # For local clones the live checkout may not have the candidate object yet.
    # Inspect the source history without fetching into the live object database.
    if not _is_ancestor(source, base, candidate):
        raise GitError("Candidate is not a strict fast-forward of the installation")
    return RuntimePromotePlan(str(target), str(source), target_branch, base, candidate)


def validate_runtime_promote(plan: RuntimePromotePlan, *, installation_root: Path | None) -> None:
    source = Path(plan.source_repo_path)
    _inspect(installation_root, source, plan.target_branch, expected=plan)
    _check_python_imports(source, os.name, subprocess.run, promotion=True)
    # Imports execute candidate code. Catch tracked/untracked effects or drift
    # during the check before showing a card or handing off to the controller.
    _inspect(installation_root, source, plan.target_branch, expected=plan)


def prepare_runtime_promote(
    installation_root: Path | None, source_path: Path, target_branch: str = "main",
) -> tuple[RuntimePromotePlan, str]:
    plan = _inspect(installation_root, source_path, target_branch)
    validate_runtime_promote(plan, installation_root=installation_root)
    source = Path(plan.source_repo_path)
    commit_range = f"{plan.base_oid}..{plan.candidate_oid}"
    # Refuse oversized cards rather than silently hiding unreviewed commits.
    commits = _git(source, "log", "--no-color", "--no-decorate", "--no-show-signature", "--format=%H %s",
                   commit_range, "--", max_output=50_000)
    diffstat = _git(source, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--stat",
                    plan.base_oid, plan.candidate_oid, "--", max_output=50_000)
    if len(commits) > 50_000 or len(diffstat) > 50_000:
        raise GitError("Promotion preview is too large; review a smaller fast-forward")
    source_branch = _branch_ref(source).removeprefix("refs/heads/")
    preview = (
        "LIVE RUNTIME PROMOTION\n"
        f"Installation root: {plan.installation_root}\n"
        f"Target branch: {plan.target_branch}\n"
        f"Current {plan.target_branch} OID (base_oid): {plan.base_oid}\n"
        f"Source repo: {plan.source_repo_path}\n"
        f"Source branch: {'(detached HEAD)' if source_branch == 'HEAD' else source_branch}\n"
        f"Candidate OID (candidate_oid): {plan.candidate_oid}\n"
        "Import smoke check: PASSED (rechecked on approval)\n"
        "Remote push: NO\n"
        "Review test/lint output separately before approving. Approval requests a live restart.\n"
        f"\nCommits ({commit_range}):\n{commits.decode('utf-8', 'replace')}"
        f"\nDiffstat:\n{diffstat.decode('utf-8', 'replace') or '(no file changes)'}"
    )
    return plan, _visible(preview)
