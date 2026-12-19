"""Provider input accounting and projection onto the shared telemetry contract."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from core.context_harness import (
    ContextComposition,
    ContextTelemetrySnapshot,
    SessionMemorySnapshot,
)


def _field(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def _count(value: Any, name: str) -> int | None:
    count = _field(value, name)
    return count if type(count) is int and count >= 0 else None


def input_token_counts(usage: Any) -> tuple[int | None, int | None, int | None]:
    """Return (total input, cache reads, non-read input) from SDK objects or dicts.

    OpenAI Chat/Responses (and Gemini's OpenAI-compatible endpoint) report
    inclusive totals. Vertex's prompt_token_count is also inclusive. Claude's
    input_tokens excludes both cache reads and cache writes; writes are not hits.
    Missing cache data is unknown, not a measured zero-percent hit rate.
    """
    total = _count(usage, "prompt_tokens")
    if total is not None:
        cached = _count(_field(usage, "prompt_tokens_details"), "cached_tokens")
    elif (total := _count(usage, "prompt_token_count")) is not None:
        cached = _count(usage, "cached_content_token_count")
    elif (total := _count(usage, "promptTokenCount")) is not None:
        cached = _count(usage, "cachedContentTokenCount")
    else:
        total = _count(usage, "input_tokens")
        cached = _count(_field(usage, "input_tokens_details"), "cached_tokens")
        read = _count(usage, "cache_read_input_tokens")
        written = _count(usage, "cache_creation_input_tokens")
        if total is not None and (read is not None or written is not None):
            non_read = total + (written or 0)
            return non_read + (read or 0), read, non_read if read is not None else None

    if cached is None:
        cached = _count(usage, "cached_input_tokens")
    if cached is None:
        cached = _count(usage, "cached_tokens")
    return total, cached, _count(usage, "uncached_input_tokens")


def build_context_telemetry(
    composition: ContextComposition,
    *,
    previous: ContextTelemetrySnapshot | None = None,
    memory: SessionMemorySnapshot | None = None,
) -> ContextTelemetrySnapshot:
    """Use the latest request's real input, not the planner's conservative max.

    The estimate is for the local context when no measurement is available.
    Preserve session/rebase metadata and never carry forward stale cache data.
    """
    total = composition.measured_input_tokens
    cached = uncached = pct = None
    if total is not None and total > 0:
        cached = composition.measured_cached_tokens
        uncached = composition.measured_uncached_tokens
        if cached is not None and not 0 <= cached <= total:
            cached = None
        if uncached is not None and not 0 <= uncached <= total:
            uncached = None
        if cached is not None:
            uncached = total - cached
        elif uncached is not None:
            cached = total - uncached
        if cached is not None:
            pct = round(100 * cached / total)
    else:
        total = None

    previous = previous if previous is not None else ContextTelemetrySnapshot()
    chapter_count = previous.chapter_count
    has_working_state = previous.has_working_state
    if memory is not None:
        chapter_count = len(memory.chapters)
        has_working_state = memory.working_state is not None and not memory.working_state.is_empty()

    return replace(
        previous,
        tokens=total if total is not None else max(0, composition.estimated_total_tokens),
        tokens_source="measured" if total is not None else "estimated",
        cached_tokens=cached,
        uncached_tokens=uncached,
        cache_hit_pct=pct,
        reclaimable_tokens=max(0, composition.reclaimable_tokens),
        chapter_count=chapter_count,
        has_working_state=has_working_state,
    )
