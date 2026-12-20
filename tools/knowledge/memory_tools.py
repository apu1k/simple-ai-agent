"""Head-agent tools for explicit, durable memories."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from runtime.state import runtime_data_root
from tools._base import tool
from tools.knowledge import runtime
from tools.knowledge.memory_store import (
    MAX_CONTENT_CHARS,
    MAX_REASON_CHARS,
    MAX_TAG_CHARS,
    MAX_TAGS,
    MEMORY_CATEGORIES,
    MemoryStore,
    is_active_memory,
    iter_memory_file,
    memory_path,
    normalize_category,
    truncate_text,
)
from tools.knowledge.models import evidence_age_days

if TYPE_CHECKING:
    from runtime.state import AgentState

_LOGGER = logging.getLogger(__name__)
_ID = {"type": "string", "description": "ID of an active memory from memory_list."}
_CONTENT = {
    "type": "string",
    "description": "One concise durable memory. Never include secrets.",
    "minLength": 1,
    "maxLength": MAX_CONTENT_CHARS,
}
_CATEGORY = {
    "type": "string",
    "description": "Memory category.",
    "enum": list(MEMORY_CATEGORIES),
}
_TAGS = {
    "type": "array",
    "description": "Optional short tags; normalized to lowercase.",
    "items": {"type": "string", "maxLength": MAX_TAG_CHARS},
    "maxItems": MAX_TAGS,
    "default": None,
}
_PINNED = {
    "type": "boolean",
    "description": "Include in the always-loaded profile if space allows.",
}


def _schedule_sync(path: Path, *ids: str, data_root: Path) -> None:
    try:
        runtime.schedule_memory_sync(path, *ids, data_root=data_root)
    except RuntimeError:
        # A thread-start failure shouldn't make the agent retry a committed write.
        _LOGGER.exception("Could not schedule durable memory sync")


@tool(
    description="Save a durable user preference, profile detail, project fact, decision, or lesson. "
    "Use memory_list to check for duplicates; supersede stale entries rather than keeping both.",
    params={
        "content": _CONTENT,
        "category": {**_CATEGORY, "default": "fact"},
        "tags": _TAGS,
        "pinned": {**_PINNED, "default": False},
        "supersedes_id": {
            **_ID,
            "description": "Existing memory to replace and deactivate.",
            "default": None,
        },
    },
    requires_state=True,
)
def memory_save(
    state: AgentState,
    content: str,
    category: str = "fact",
    tags: list[str] | None = None,
    pinned: bool = False,
    supersedes_id: str | None = None,
) -> str:
    root = runtime_data_root(state).absolute()
    store = MemoryStore(root)
    memory_id = store.save(content, category, tags, pinned, supersedes_id)
    ids = (memory_id,) if supersedes_id is None else (supersedes_id, memory_id)
    _schedule_sync(store.path, *ids, data_root=root)
    return json.dumps({"status": "saved", "id": memory_id})


@tool(
    description="Update an active durable memory in place. Omitted fields are unchanged.",
    params={
        "memory_id": _ID,
        "content": {**_CONTENT, "default": None},
        "category": {**_CATEGORY, "default": None},
        "tags": _TAGS,
        "pinned": {**_PINNED, "default": None},
    },
    requires_state=True,
)
def memory_update(
    state: AgentState,
    memory_id: str,
    content: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    pinned: bool | None = None,
) -> str:
    root = runtime_data_root(state).absolute()
    store = MemoryStore(root)
    store.update(memory_id, content, category, tags, pinned)
    _schedule_sync(store.path, memory_id, data_root=root)
    return json.dumps({"status": "updated", "id": memory_id})


@tool(
    description="Deactivate a durable memory so it no longer appears in searches or the profile. "
    "Keeps the historical record and does not alter chat history.",
    params={
        "memory_id": _ID,
        "reason": {
            "type": "string",
            "description": "Optional short audit note, without secrets.",
            "maxLength": MAX_REASON_CHARS,
            "default": "",
        },
    },
    requires_state=True,
)
def memory_forget(state: AgentState, memory_id: str, reason: str = "") -> str:
    root = runtime_data_root(state).absolute()
    store = MemoryStore(root)
    store.forget(memory_id, reason)
    _schedule_sync(store.path, memory_id, data_root=root)
    return json.dumps({"status": "forgotten", "id": memory_id})


@tool(
    description="List concise previews and IDs of durable memories to inspect or deduplicate them.",
    params={
        "category": {**_CATEGORY, "default": None},
        "pinned_only": {
            "type": "boolean",
            "description": "Only explicitly pinned memories.",
            "default": False,
        },
        "include_inactive": {
            "type": "boolean",
            "description": "Include forgotten and superseded memories.",
            "default": False,
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "description": "Maximum entries.",
            "default": 30,
        },
    },
    requires_state=True,
)
def memory_list(
    state: AgentState,
    category: str | None = None,
    pinned_only: bool = False,
    include_inactive: bool = False,
    limit: int = 30,
) -> str:
    if category is not None:
        category = normalize_category(category)
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100.")
    now = datetime.now(UTC)
    matches: list[tuple[float, int, dict[str, Any]]] = []
    for line, content, metadata in iter_memory_file(memory_path(runtime_data_root(state))):
        active = is_active_memory(metadata)
        pinned = metadata.get("pinned") is True
        if not (include_inactive or active) or (pinned_only and not pinned):
            continue
        if category is not None and metadata.get("category") != category:
            continue
        age = evidence_age_days(metadata, now)
        matches.append(
            (
                age if age is not None else float("inf"),
                -line,
                {
                    "id": metadata.get("id"),
                    "content": truncate_text(" ".join(content.split()), 240),
                    "category": metadata.get("category"),
                    "tags": metadata.get("tags", []),
                    "pinned": pinned,
                    "active": active,
                    "superseded_by": metadata.get("superseded_by"),
                    "updated_at": metadata.get("updated_at")
                    or metadata.get("created_at"),
                },
            )
        )
    matches.sort(key=lambda entry: entry[:2])
    return json.dumps(
        {"memories": [item for _, _, item in matches[:limit]]}, ensure_ascii=True
    )
