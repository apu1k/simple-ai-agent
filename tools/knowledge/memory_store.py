"""Durable JSONL memory. Existing lines are preserved until explicitly mutated."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from tools.knowledge.models import evidence_age_days

MEMORY_CATEGORIES = ("profile", "preference", "project", "decision", "fact", "lesson")
MAX_CONTENT_CHARS = 2000
MAX_TAGS = 12
MAX_TAG_CHARS = 40
MAX_REASON_CHARS = 240
PROFILE_HEADER = "Living memory (user profile & active context):"
_CONTENT_KEYS = ("content", "text", "memory")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:[A-Z0-9-]+ )*PRIVATE KEY(?: BLOCK)?-----", re.IGNORECASE
)
_WRITE_LOCK = threading.Lock()


def memory_path(root: Path) -> Path:
    return root / "runtime" / "knowledge" / "memory.jsonl"


def is_active_memory(metadata: dict[str, Any]) -> bool:
    return metadata.get("active") is not False and not metadata.get("superseded_by")


def iter_memory_file(path: Path) -> Iterator[tuple[int, str, dict[str, Any]]]:
    """Read one atomic snapshot, including legacy lines and inactive records."""
    # Close the read handle before a concurrent replace (also works on Windows).
    with _WRITE_LOCK:
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                lines = list(handle)
        except OSError:
            return
    for number, line in enumerate(lines, 1):
        parsed = _parse_line(line)
        if parsed is not None:
            yield number, *parsed


def _parse_line(line: str) -> tuple[str, dict[str, Any]] | None:
    text = line.strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return text, {"format": "text"}
    if not isinstance(value, dict):
        return _readable_text(value) or text, {"format": "json"}

    metadata = {key: item for key, item in value.items() if key not in _CONTENT_KEYS}
    metadata.setdefault("format", "jsonl")
    for key in _CONTENT_KEYS:
        item = value.get(key)
        if item is not None and (content := _readable_text(item)):
            return content, metadata
    return text, metadata


def _readable_text(value: Any) -> str:
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8").strip()
    return json.dumps(value, ensure_ascii=True, sort_keys=True)


def normalize_category(category: str) -> str:
    normalized = category.strip().lower()
    if normalized not in MEMORY_CATEGORIES:
        raise ValueError(
            f"Memory category must be one of: {', '.join(MEMORY_CATEGORIES)}."
        )
    return normalized


def _reject_secrets(*texts: str) -> None:
    if any(_PRIVATE_KEY.search(text) for text in texts):
        raise ValueError("Memory must not contain private keys.")
    try:
        from llm.providers import PROVIDERS
    except (ImportError, OSError, ValueError):
        return

    if not isinstance(PROVIDERS, Mapping):
        return
    for provider in PROVIDERS.values():
        key = (
            provider.get("api_key")
            if isinstance(provider, Mapping)
            else getattr(provider, "api_key", None)
        )
        if (
            isinstance(key, str)
            and len(key) >= 8
            and any(key in text for text in texts)
        ):
            raise ValueError("Memory must not contain configured API keys.")


def _bounded_text(
    text: str, max_chars: int, name: str, *, required: bool = False
) -> str:
    text = text.strip()
    if (required and not text) or len(text) > max_chars:
        qualifier = "be nonempty and " if required else ""
        raise ValueError(
            f"{name} must {qualifier}contain at most {max_chars} characters."
        )
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{name} must be valid UTF-8.") from None
    return text


def _normalize_tags(tags: list[str]) -> list[str]:
    if not isinstance(tags, list):
        raise TypeError("Memory tags must be a list.")
    if len(tags) > MAX_TAGS:
        raise ValueError(f"Memory must have at most {MAX_TAGS} tags.")
    result: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            raise TypeError("Memory tags must be strings.")
        normalized = " ".join(tag.lower().split())
        if normalized and normalized not in result:
            result.append(_bounded_text(normalized, MAX_TAG_CHARS, "Each tag"))
    return result


def _structured_fields(
    content: str, category: str, tags: list[str], pinned: bool
) -> dict[str, Any]:
    normalized_tags = _normalize_tags(tags)
    _reject_secrets(content, *tags, *normalized_tags)
    if not isinstance(pinned, bool):
        raise TypeError("pinned must be a boolean.")
    return {
        "content": _bounded_text(
            content, MAX_CONTENT_CHARS, "Memory content", required=True
        ),
        "category": normalize_category(category),
        "tags": normalized_tags,
        "pinned": pinned,
    }


class MemoryStore:
    def __init__(self, root: Path):
        self.path = memory_path(root)

    def save(
        self,
        content: str,
        category: str = "fact",
        tags: list[str] | None = None,
        pinned: bool = False,
        supersedes_id: str | None = None,
    ) -> str:
        fields = _structured_fields(
            content, category, tags if tags is not None else [], pinned
        )
        with _WRITE_LOCK:
            lines = self._read_lines()
            now = _utc_now()
            memory_id = f"mem_{uuid4().hex[:12]}"
            if supersedes_id is not None:
                index, old_content, metadata = self._find_active(lines, supersedes_id)
                lines[index] = _json_line(
                    {
                        **metadata,
                        "content": old_content,
                        "active": False,
                        "superseded_by": memory_id,
                        "updated_at": now,
                    }
                )
            lines.append(
                _json_line(
                    {
                        "id": memory_id,
                        **fields,
                        "active": True,
                        "superseded_by": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            )
            self._write_lines(lines)
        return memory_id

    def update(
        self,
        memory_id: str,
        content: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        pinned: bool | None = None,
    ) -> None:
        with _WRITE_LOCK:
            lines = self._read_lines()
            index, old_content, metadata = self._find_active(lines, memory_id)
            fields = _structured_fields(
                old_content if content is None else content,
                (metadata.get("category") or "fact") if category is None else category,
                (metadata.get("tags") or []) if tags is None else tags,
                (metadata.get("pinned") is True) if pinned is None else pinned,
            )
            now = _utc_now()
            lines[index] = _json_line(
                {
                    **metadata,
                    **fields,
                    "active": True,
                    "superseded_by": None,
                    "created_at": metadata.get("created_at") or now,
                    "updated_at": now,
                }
            )
            self._write_lines(lines)

    def forget(self, memory_id: str, reason: str = "") -> None:
        _reject_secrets(reason)
        reason = _bounded_text(reason, MAX_REASON_CHARS, "Forget reason")
        with _WRITE_LOCK:
            lines = self._read_lines()
            index, content, metadata = self._find_active(lines, memory_id)
            if reason:
                metadata["forgotten_reason"] = reason
            lines[index] = _json_line(
                {
                    **metadata,
                    "content": content,
                    "active": False,
                    "updated_at": _utc_now(),
                }
            )
            self._write_lines(lines)

    def _read_lines(self) -> list[str]:
        try:
            with self.path.open(encoding="utf-8", errors="surrogateescape") as handle:
                return [line.rstrip("\n") for line in handle]
        except FileNotFoundError:
            return []

    def _write_lines(self, lines: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                errors="surrogateescape",
                newline="\n",
                dir=self.path.parent,
                prefix=".memory-",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                for line in lines:
                    handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    @staticmethod
    def _find_active(
        lines: list[str], memory_id: str
    ) -> tuple[int, str, dict[str, Any]]:
        if memory_id:
            for index, line in enumerate(lines):
                parsed = _parse_line(line)
                if parsed is not None:
                    content, metadata = parsed
                    if metadata.get("id") == memory_id and is_active_memory(metadata):
                        return index, content, metadata
        raise ValueError("No active memory with that ID.")


def _json_line(record: dict[str, Any]) -> str:
    text = json.dumps(record, ensure_ascii=False)
    # SimpleMemoryStore uses splitlines(), which recognizes these as line breaks.
    text = (
        text.replace("\x85", r"\u0085")
        .replace("\u2028", r"\u2028")
        .replace("\u2029", r"\u2029")
    )
    # Keep legacy escaped surrogates escaped when rewriting an old entry.
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 1:
        return "…"[: max(0, max_chars)]
    prefix = text[: max_chars - 1].rstrip()
    words = prefix.rsplit(maxsplit=1)
    if len(words) == 2 and len(words[0]) >= len(prefix) / 2:
        prefix = words[0]
    return prefix + "…"


def load_living_memory_prompt_block(root: Path, max_chars: int = 2400) -> str:
    """Load the user-editable profile and active pinned/profile memories."""
    if max_chars <= len(PROFILE_HEADER) + 2:
        return ""
    path = memory_path(root)
    try:
        with path.with_name("profile.md").open(
            encoding="utf-8", errors="replace"
        ) as handle:
            profile = handle.read(max_chars + 1).strip()
    except OSError:
        profile = ""

    now = datetime.now(UTC)
    candidates: list[tuple[bool, float, str]] = []
    for _, content, metadata in iter_memory_file(path):
        pinned = metadata.get("pinned") is True
        if is_active_memory(metadata) and (
            pinned or metadata.get("category") == "profile"
        ):
            age = evidence_age_days(metadata, now)
            candidates.append(
                (not pinned, age if age is not None else float("inf"), content)
            )
    candidates.sort(key=lambda item: item[:2])

    parts = [PROFILE_HEADER]
    remaining = max_chars - len(PROFILE_HEADER)
    sections = ([profile] if profile else []) + [
        "- " + " ".join(content.split()) for _, _, content in candidates
    ]
    for section in sections:
        if remaining <= 4:
            break
        snippet = truncate_text(section, remaining - 2)
        parts.append(snippet)
        remaining -= len(snippet) + 2
        if snippet != section:
            break
    return "\n\n".join(parts) if len(parts) > 1 else ""
