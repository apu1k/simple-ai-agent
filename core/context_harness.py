"""Shared contracts for the Head-agent Stateful Elastic Context Harness.

Pure data models and serialization helpers shared by:
  - the deterministic Rebase planner & Working State / Continuity engine,
  - runtime/agent integration (keeping visible chat decoupled from model context),
  - quiet telemetry across local runtime, FastAPI server, remote client, and TUI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

RebaseAction = Literal[
    "append",
    "rebase_clean",
    "rebase_working",
    "rebase_required",
    "preserve_protocol",
]

RebaseReason = Literal[
    "none",
    "manual",
    "idle",
    "warm_reclaim",
    "model_limit",
    "chat_load",
]

TokensSource = Literal["measured", "estimated"]


def _clean_str_tuple(raw: Any, *, max_items: int = 12, max_chars: int = 320) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = " ".join(str(item or "").split()).strip()
        if not text:
            continue
        if len(text) > max_chars:
            text = text[: max_chars - 1].rstrip() + "…"
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= max_items:
            break
    return tuple(out)


def _int_or_zero(value: Any, *, minimum: int = 0) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return minimum
    return max(minimum, parsed)


def _opt_int(value: Any, *, minimum: int = 0) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(minimum, parsed)


@dataclass(frozen=True)
class ContextPolicy:
    """Deterministic knobs governing the unified Rebase engine."""

    dialogue_budget_tokens: int = 12_000
    dialogue_max_turns: int = 32
    working_state_budget_tokens: int = 1_500
    continuity_budget_tokens: int = 1_500
    max_continuity_chapters: int = 3
    idle_threshold_minutes: float = 20.0
    min_idle_reclaim_tokens: int = 4_000
    warm_soft_threshold_tokens: int = 60_000
    min_warm_reclaim_tokens: int = 25_000
    working_evidence_budget_tokens: int = 18_000
    working_keep_recent_turns: int = 2
    model_safety_fraction: float = 0.80
    default_model_context_tokens: int = 128_000
    reserved_response_tokens: int = 12_000

    def safety_limit_tokens(self, model_context_limit: int | None = None) -> int:
        limit = (
            model_context_limit
            if isinstance(model_context_limit, int) and model_context_limit > 0
            else self.default_model_context_tokens
        )
        by_fraction = int(limit * self.model_safety_fraction)
        by_reserve = max(8_000, limit - self.reserved_response_tokens)
        return max(8_000, min(by_fraction, by_reserve))


@dataclass(frozen=True)
class WorkingState:
    """Compact 4-section card describing what is true and active *now*."""

    objective: str = ""
    active_constraints: tuple[str, ...] = ()
    current_decisions: tuple[str, ...] = ()
    unfinished_work: tuple[str, ...] = ()
    covered_through_turn: int = 0
    updated_at: str = ""

    def is_empty(self) -> bool:
        return not (
            self.objective.strip()
            or self.active_constraints
            or self.current_decisions
            or self.unfinished_work
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "active_constraints": list(self.active_constraints),
            "current_decisions": list(self.current_decisions),
            "unfinished_work": list(self.unfinished_work),
            "covered_through_turn": self.covered_through_turn,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> WorkingState | None:
        if not isinstance(data, dict):
            return None
        state = cls(
            objective=" ".join(str(data.get("objective") or "").split()).strip()[:500],
            active_constraints=_clean_str_tuple(data.get("active_constraints")),
            current_decisions=_clean_str_tuple(data.get("current_decisions")),
            unfinished_work=_clean_str_tuple(data.get("unfinished_work")),
            covered_through_turn=_int_or_zero(data.get("covered_through_turn")),
            updated_at=str(data.get("updated_at") or "").strip(),
        )
        return None if state.is_empty() else state

    def render_prompt_block(self) -> str:
        if self.is_empty():
            return ""
        lines = ["[WORKING STATE — CURRENT OBJECTIVE & CONSTRAINTS]"]
        if self.objective:
            lines.append(f"Objective: {self.objective}")
        if self.active_constraints:
            lines.append("Active constraints:")
            lines.extend(f"- {item}" for item in self.active_constraints)
        if self.current_decisions:
            lines.append("Current decisions:")
            lines.extend(f"- {item}" for item in self.current_decisions)
        if self.unfinished_work:
            lines.append("Unfinished work:")
            lines.extend(f"- {item}" for item in self.unfinished_work)
        return "\n".join(lines)


@dataclass(frozen=True)
class ContinuityChapter:
    """Write-once historical bridge for a closed span of earlier turns."""

    chapter_index: int
    start_turn: int
    end_turn: int
    title: str
    summary: str = ""
    key_decisions: tuple[str, ...] = ()
    key_outcomes: tuple[str, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_index": self.chapter_index,
            "start_turn": self.start_turn,
            "end_turn": self.end_turn,
            "title": self.title,
            "summary": self.summary,
            "key_decisions": list(self.key_decisions),
            "key_outcomes": list(self.key_outcomes),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ContinuityChapter | None:
        if not isinstance(data, dict):
            return None
        title = " ".join(str(data.get("title") or "").split()).strip()[:160]
        summary = " ".join(str(data.get("summary") or "").split()).strip()[:600]
        decisions = _clean_str_tuple(data.get("key_decisions"), max_items=6, max_chars=240)
        outcomes = _clean_str_tuple(data.get("key_outcomes"), max_items=6, max_chars=240)
        if not (title or summary or decisions or outcomes):
            return None
        return cls(
            chapter_index=_int_or_zero(data.get("chapter_index"), minimum=1),
            start_turn=_int_or_zero(data.get("start_turn"), minimum=1),
            end_turn=_int_or_zero(data.get("end_turn"), minimum=1),
            title=title or f"Turns {data.get('start_turn')}-{data.get('end_turn')}",
            summary=summary,
            key_decisions=decisions,
            key_outcomes=outcomes,
            created_at=str(data.get("created_at") or "").strip(),
        )

    def render_prompt_block(self) -> str:
        header = f"Chapter {self.chapter_index} (turns {self.start_turn}-{self.end_turn}): {self.title}"
        lines = [header]
        if self.summary:
            lines.append(f"  Summary: {self.summary}")
        if self.key_decisions:
            lines.append("  Decisions: " + "; ".join(self.key_decisions))
        if self.key_outcomes:
            lines.append("  Outcomes: " + "; ".join(self.key_outcomes))
        return "\n".join(lines)


@dataclass(frozen=True)
class SessionMemorySnapshot:
    """Durable per-chat Working State + write-once Continuity Chapters."""

    working_state: WorkingState | None = None
    chapters: tuple[ContinuityChapter, ...] = ()
    total_archived_chapters: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "working_state": self.working_state.to_dict() if self.working_state else None,
            "chapters": [chapter.to_dict() for chapter in self.chapters],
            "total_archived_chapters": self.total_archived_chapters,
        }

    @classmethod
    def from_dict(cls, data: Any) -> SessionMemorySnapshot:
        if not isinstance(data, dict):
            return cls()
        raw_chapters = data.get("chapters")
        chapters: list[ContinuityChapter] = []
        if isinstance(raw_chapters, list):
            for entry in raw_chapters:
                parsed = ContinuityChapter.from_dict(entry)
                if parsed is not None:
                    chapters.append(parsed)
        return cls(
            working_state=WorkingState.from_dict(data.get("working_state")),
            chapters=tuple(chapters),
            total_archived_chapters=_int_or_zero(data.get("total_archived_chapters")),
        )


@dataclass(frozen=True)
class ContextComposition:
    """Token composition & measured provider usage for trigger decisions and telemetry."""

    estimated_total_tokens: int = 0
    system_and_tools_tokens: int = 0
    working_state_tokens: int = 0
    continuity_tokens: int = 0
    dialogue_tokens: int = 0
    active_tool_tokens: int = 0
    reclaimable_tokens: int = 0
    model_context_limit: int = 128_000
    measured_input_tokens: int | None = None
    measured_cached_tokens: int | None = None
    measured_uncached_tokens: int | None = None

    @property
    def effective_total_tokens(self) -> int:
        if self.measured_input_tokens is not None and self.measured_input_tokens > 0:
            return max(self.measured_input_tokens, self.estimated_total_tokens)
        return self.estimated_total_tokens

    @property
    def cache_hit_ratio(self) -> float | None:
        if (
            self.measured_input_tokens is None
            or self.measured_input_tokens <= 0
            or self.measured_cached_tokens is None
        ):
            return None
        return max(0.0, min(1.0, self.measured_cached_tokens / self.measured_input_tokens))

    def to_dict(self) -> dict[str, Any]:
        return {
            "estimated_total_tokens": self.estimated_total_tokens,
            "system_and_tools_tokens": self.system_and_tools_tokens,
            "working_state_tokens": self.working_state_tokens,
            "continuity_tokens": self.continuity_tokens,
            "dialogue_tokens": self.dialogue_tokens,
            "active_tool_tokens": self.active_tool_tokens,
            "reclaimable_tokens": self.reclaimable_tokens,
            "model_context_limit": self.model_context_limit,
            "measured_input_tokens": self.measured_input_tokens,
            "measured_cached_tokens": self.measured_cached_tokens,
            "measured_uncached_tokens": self.measured_uncached_tokens,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ContextComposition:
        if not isinstance(data, dict):
            return cls()
        return cls(
            estimated_total_tokens=_int_or_zero(data.get("estimated_total_tokens")),
            system_and_tools_tokens=_int_or_zero(data.get("system_and_tools_tokens")),
            working_state_tokens=_int_or_zero(data.get("working_state_tokens")),
            continuity_tokens=_int_or_zero(data.get("continuity_tokens")),
            dialogue_tokens=_int_or_zero(data.get("dialogue_tokens")),
            active_tool_tokens=_int_or_zero(data.get("active_tool_tokens")),
            reclaimable_tokens=_int_or_zero(data.get("reclaimable_tokens")),
            model_context_limit=_int_or_zero(data.get("model_context_limit"), minimum=1) or 128_000,
            measured_input_tokens=_opt_int(data.get("measured_input_tokens")),
            measured_cached_tokens=_opt_int(data.get("measured_cached_tokens")),
            measured_uncached_tokens=_opt_int(data.get("measured_uncached_tokens")),
        )


@dataclass(frozen=True)
class RebaseDecision:
    """Output of the deterministic Rebase planner evaluated before a turn."""

    action: RebaseAction
    reason: RebaseReason
    composition: ContextComposition = field(default_factory=ContextComposition)
    keep_recent_tool_turns: int = 0
    summary: str = ""


@dataclass(frozen=True)
class ContextTelemetrySnapshot:
    """Quiet, wire-safe context status surfaced in runtime/server/remote/TUI."""

    tokens: int = 0
    tokens_source: TokensSource = "estimated"
    reclaimable_tokens: int = 0
    cached_tokens: int | None = None
    uncached_tokens: int | None = None
    cache_hit_pct: int | None = None
    chapter_count: int = 0
    has_working_state: bool = False
    last_rebase_reason: str | None = None
    last_rebase_saved_tokens: int = 0
    last_rebase_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens": self.tokens,
            "tokens_source": self.tokens_source,
            "reclaimable_tokens": self.reclaimable_tokens,
            "cached_tokens": self.cached_tokens,
            "uncached_tokens": self.uncached_tokens,
            "cache_hit_pct": self.cache_hit_pct,
            "chapter_count": self.chapter_count,
            "has_working_state": self.has_working_state,
            "last_rebase_reason": self.last_rebase_reason,
            "last_rebase_saved_tokens": self.last_rebase_saved_tokens,
            "last_rebase_at": self.last_rebase_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ContextTelemetrySnapshot:
        if not isinstance(data, dict):
            return cls()
        raw_source = str(data.get("tokens_source") or "estimated").strip()
        source: TokensSource = "measured" if raw_source == "measured" else "estimated"
        reason = data.get("last_rebase_reason")
        rebased_at = data.get("last_rebase_at")
        raw_pct = _opt_int(data.get("cache_hit_pct"))
        if raw_pct is not None:
            raw_pct = min(100, raw_pct)
        return cls(
            tokens=_int_or_zero(data.get("tokens")),
            tokens_source=source,
            reclaimable_tokens=_int_or_zero(data.get("reclaimable_tokens")),
            cached_tokens=_opt_int(data.get("cached_tokens")),
            uncached_tokens=_opt_int(data.get("uncached_tokens")),
            cache_hit_pct=raw_pct,
            chapter_count=_int_or_zero(data.get("chapter_count")),
            has_working_state=bool(data.get("has_working_state", False)),
            last_rebase_reason=str(reason).strip() if reason else None,
            last_rebase_saved_tokens=_int_or_zero(data.get("last_rebase_saved_tokens")),
            last_rebase_at=str(rebased_at).strip() if rebased_at else None,
        )
