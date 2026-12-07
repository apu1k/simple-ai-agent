"""
editing/model.py

Data models for the pending-edit workflow.
No logic — just types.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class FileEdit:
    """A single find-and-replace operation within a file."""
    find: str
    replace: str


EditStatus = Literal["pending", "applying", "applied", "rejected", "outcome_unknown"]
EditKind = Literal["edit", "create", "move", "delete", "copy", "git_commit", "sandbox_job", "sandbox_apply"]


@dataclass(frozen=True)
class GitCommitPlan:
    files: list[str]
    message: str
    branch: str
    remote: str
    remote_ref: str
    url_sha256: str
    base: str
    tree: str


@dataclass(frozen=True)
class SandboxJobPlan:
    job_id: str
    profile_json: str
    preview_sha256: str
    preview_summary_json: str
    provider: str
    model: str
    task_prompt: str
    queue_db_path: str
    runs_root: str
    depends_on_job_id: str | None = None
    max_steps: int = 48
    max_tool_calls: int = 200
    deadline_seconds: float = 900.0
    compact_trigger_bytes: int = 512 * 1024
    keep_recent_steps: int = 4
    memory_mb: int = 4096
    cpus: int = 2
    allow_sensitive_names: bool = False


@dataclass(frozen=True)
class SandboxApplyPlan:
    job_id: str
    preview_sha256: str
    bundle_sha256: str
    queue_db_path: str
    review_dir: str
    sources: list[str]
    files: list[str]
    allow_overwrite: bool = False


@dataclass
class PendingEdit:
    """
    A proposed file change or filesystem operation that requires user approval
    before it is written/applied.

    Lifecycle:
        pending  →  applied   (user ran \\approve <id>)
        pending  →  rejected  (user ran \\reject <id>)
    """
    id: int
    path: Path
    original_content: str
    new_content: str
    diff: str
    edits: list[FileEdit]
    status: EditStatus = "pending"
    kind: EditKind = "edit"

    # Used by pending filesystem operations such as move/copy/delete.
    destination_path: Path | None = None
    recursive: bool = False
    force: bool = False
    is_directory: bool = False
    git_commit: GitCommitPlan | None = None
    sandbox_job: SandboxJobPlan | None = None
    sandbox_apply: SandboxApplyPlan | None = None
