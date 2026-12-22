"""
editing/model.py

Data models for the pending-edit workflow.
Shared types and Sandbox worker-settings validation.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from night_shifts.sandbox_policy import SandboxPolicy, validate_sandbox_policy


@dataclass(frozen=True)
class FileEdit:
    """A single find-and-replace operation within a file."""
    find: str
    replace: str


EditStatus = Literal["pending", "applying", "applied", "rejected", "outcome_unknown"]
EditKind = Literal[
    "edit", "create", "move", "delete", "copy", "git_commit", "git_push", "sandbox_job", "sandbox_apply",
    "runtime_promote",
]


@dataclass(frozen=True)
class GitCommitPlan:
    files: list[str]
    message: str
    branch: str
    base: str
    tree: str
    base_entries: dict[str, str] = field(default_factory=dict)
    reviewed_entries: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class GitPushPlan:
    branch: str
    commit: str
    remote: str
    remote_ref: str
    url_sha256: str


@dataclass(frozen=True)
class RuntimePromotePlan:
    installation_root: str
    source_repo_path: str
    target_branch: str
    base_oid: str
    candidate_oid: str


def validate_worker_model_settings(raw: object) -> dict[str, Any]:
    """Return a snapshot of the strictly allowlisted, non-secret worker settings."""
    # runtime.state imports EditStore, which in turn imports this module.
    from runtime.state import (
        ANTHROPIC_REASONING_EFFORTS,
        GEMINI_THINKING_LEVELS,
        OPENAI_REASONING_EFFORTS,
    )

    if not isinstance(raw, dict):
        raise ValueError("Worker model settings must be an object")  # noqa: TRY004 - invalid serialized input
    efforts = {
        "openai_reasoning_effort": OPENAI_REASONING_EFFORTS,
        "anthropic_reasoning_effort": ANTHROPIC_REASONING_EFFORTS,
        "gemini_thinking_level": GEMINI_THINKING_LEVELS,
    }
    settings: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "openai_flex":
            if type(value) is not bool:
                raise ValueError("openai_flex must be a boolean")
        elif isinstance(key, str) and key in efforts:
            if value is not None and (type(value) is not str or value not in efforts[key]):
                raise ValueError(f"Invalid {key}; expected one of {', '.join(efforts[key])} or null")
        else:
            raise ValueError("Unknown worker model setting")
        settings[key] = value
    return settings


def validate_sandbox_verification(command: str, source: str) -> tuple[str, str]:
    if not isinstance(command, str) or any(ch in command for ch in "\0\r\n"):
        raise ValueError("verify_command must be a single line without NULs")
    command = command.strip()
    if len(command) > 512:
        raise ValueError("verify_command must be at most 512 characters")
    try:
        command.encode("utf-8")
    except UnicodeError:
        raise ValueError("verify_command must be valid UTF-8") from None
    if not isinstance(source, str) or (source and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", source)):
        raise ValueError("verify_source must be an approved writable source name or empty")
    return command, source


def resolve_sandbox_verify_source(source: str, writable_sources: Collection[str]) -> str:
    source = source or next(iter(writable_sources), "")
    if source not in writable_sources:
        raise ValueError("verify_command requires a writable verify_source")
    return source


@dataclass(frozen=True)
class SandboxJobPlan:
    """F9 proposal, not a queued run; the snapshot is created only at approval."""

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
    max_steps: int = 96
    max_tool_calls: int = 200
    deadline_seconds: float = 900.0
    compact_trigger_bytes: int = 512 * 1024
    keep_recent_steps: int = 2
    memory_mb: int = 4096
    cpus: int = 2
    allow_sensitive_names: bool = False
    model_settings: dict[str, Any] = field(default_factory=dict)

    allowed_write_globs: tuple[str, ...] | list[str] | None = ()
    denied_write_globs: tuple[str, ...] | list[str] | None = ()
    compact_every_steps: int = 16
    max_cost_usd: float = 0.0
    max_stalled_epochs: int = 3
    allow_overlap: bool = True
    verify_command: str = ""
    verify_source: str = ""

    @property
    def policy(self) -> SandboxPolicy:
        return validate_sandbox_policy({
            "allowed_write_globs": () if self.allowed_write_globs is None else self.allowed_write_globs,
            "denied_write_globs": () if self.denied_write_globs is None else self.denied_write_globs,
        })

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_settings", validate_worker_model_settings(self.model_settings))
        command, source = validate_sandbox_verification(self.verify_command, self.verify_source)
        object.__setattr__(self, "verify_command", command)
        object.__setattr__(self, "verify_source", source)
        policy = self.policy  # Normalize JSON arrays recovered from stored proposals into immutable tuples.
        object.__setattr__(self, "allowed_write_globs", policy.allowed_write_globs)
        object.__setattr__(self, "denied_write_globs", policy.denied_write_globs)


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
    host_preimages: dict[str, str | None] = field(default_factory=dict)  # source:path -> SHA-256 or absent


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
    git_push: GitPushPlan | None = None
    sandbox_job: SandboxJobPlan | None = None
    sandbox_apply: SandboxApplyPlan | None = None
    runtime_promote: RuntimePromotePlan | None = None
