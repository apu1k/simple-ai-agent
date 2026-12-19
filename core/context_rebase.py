"""Inspect, plan and rebuild model context without mutating durable history.

Callers supply usage from the current context generation (not from before a
rebase). For a rebuild, use ``select_dialogue_split`` to find the overflow,
consolidate session memory, then pass the snapshot and original saved turns to
``build_rebased_context``. Provider-specific session resets remain caller-owned.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from core import protocol
from core._context_tokens import message_tokens, value_tokens
from core.context_compaction import (
    COMPACTION_SUMMARY_KEY,
    INTERNAL_USER_KEY,
    TOOL_RESULT_SUMMARY_KEY,
)
from core.context_harness import (
    ContextComposition,
    ContextPolicy,
    RebaseDecision,
    SessionMemorySnapshot,
)
from core.working_state import fit_working_state
from llm.anthropic_transcript import NATIVE_KEY
from llm.responses_transcript import REPLAY_KEY

_DEFAULT_POLICY = ContextPolicy()
_WORKING_HEADER = "[WORKING STATE — CURRENT OBJECTIVE & CONSTRAINTS]"
_CONTINUITY_HEADER = "[CONTINUITY — PRIOR CHAPTERS]"


@dataclass(frozen=True)
class _Row:
    kind: str
    calls: tuple[str, ...] = ()
    results: tuple[str, ...] = ()
    channel: str = ""
    single_result_row: bool = False


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _blocks(value: Any) -> list[dict]:
    return [block for block in value if isinstance(block, dict)] if isinstance(value, list) else []


def _row(message: dict) -> _Row:
    role, content = message.get("role"), message.get("content")
    replay = _dict(message.get(REPLAY_KEY))
    if replay.get("kind") == "directive":
        return _Row("directive", channel=str(replay.get("scope") or ""))
    if role in ("system", "developer"):
        return _Row("system")
    if message.get(COMPACTION_SUMMARY_KEY):
        return _Row("working")
    if isinstance(content, str):
        if content.startswith(_WORKING_HEADER) and message.get(INTERNAL_USER_KEY):
            return _Row("working")
        if content.startswith(_CONTINUITY_HEADER) and message.get(INTERNAL_USER_KEY):
            return _Row("continuity")

    # Replay wrappers and raw Responses items use the same tool item shapes.
    item_type = message.get("type")
    raw_responses = item_type in ("function_call", "function_call_output", "reasoning", "message")
    if replay or raw_responses:
        items = [message] if raw_responses else _blocks(content)
        channel = f"responses:{replay.get('scope', '')}" if replay else "responses_raw"
        calls = tuple(str(item.get("call_id") or "") for item in items if item.get("type") == "function_call")
        results = tuple(str(item.get("call_id") or "") for item in items
                        if item.get("type") == "function_call_output")
        if calls or results:
            return _Row("tool", calls, results, channel, single_result_row=bool(replay))
        visible = [item for item in items if item.get("type") == "message"]
        if any(item.get("role") == "user" for item in visible):
            return _Row("user")
        if any(item.get("phase") != "commentary" for item in visible):
            return _Row("final")
        return _Row("reasoning", channel=channel)

    blocks = _blocks(content)
    calls = tuple(str(b.get("id") or "") for b in blocks if b.get("type") == "tool_use")
    results = tuple(str(b.get("tool_use_id") or "") for b in blocks if b.get("type") == "tool_result")
    if calls or results:
        # A user message can supply tool results *and* a fresh instruction.
        mixed = bool(results and any(b.get("type") != "tool_result" for b in blocks))
        return _Row("mixed" if mixed else "tool", calls, results, f"anthropic:{message.get(NATIVE_KEY, '')}",
                    single_result_row=NATIVE_KEY in message)
    if NATIVE_KEY in message and not any(block.get("type") == "text" for block in blocks):
        return _Row("internal")

    calls_list, results_list = [], []
    parts = _blocks(message.get("parts"))
    other_part = False
    for part in parts:
        call = _dict(part.get("functionCall") or part.get("function_call"))
        result = _dict(part.get("functionResponse") or part.get("function_response"))
        if call:
            calls_list.append(str(call.get("id") or call.get("name") or ""))
        elif result:
            results_list.append(str(result.get("id") or result.get("name") or ""))
        else:
            other_part = True
    if calls_list or results_list:
        return _Row("mixed" if results_list and other_part else "tool",
                    tuple(calls_list), tuple(results_list), "gemini")

    if role == "model" and parts and all(part.get("thought") for part in parts):
        return _Row("reasoning", channel="gemini")

    native_calls = _blocks(message.get("tool_calls"))
    if native_calls:
        return _Row("tool", calls=tuple(str(call.get("id") or "") for call in native_calls), channel="chat")
    if "function_call" in message and role == "assistant":
        return _Row("tool", calls=(str(_dict(message["function_call"]).get("name") or ""),), channel="function")
    if role in ("tool", "function"):
        return _Row("tool", results=(str(message.get("tool_call_id") or message.get("name") or ""),),
                    channel="chat" if role == "tool" else "function")
    if TOOL_RESULT_SUMMARY_KEY in message:
        return _Row("tool", results=("text",), channel="text")
    if message.get(INTERNAL_USER_KEY):
        return _Row("internal")
    if role == "user":
        return _Row("user")
    if role in ("assistant", "model"):
        if isinstance(content, str):
            if any(line.startswith("NATIVE TOOL CALL REQUEST:") for line in content.splitlines()):
                return _Row("tool", calls=("text",), channel="text")
            parsed = protocol.parse(content)
            if parsed.kind == "tool":
                return _Row("tool", calls=("text",), channel="text")
            if parsed.kind == "invalid":
                return _Row("internal")
        return _Row("final")
    return _Row("internal")


@dataclass(frozen=True)
class _Transcript:
    rows: list[_Row]
    rounds: list[tuple[int, int]]  # Half-open spans of complete, removable tool steps.
    open_turn: int | None
    unresolved: bool


def _inspect(messages: Sequence[dict]) -> _Transcript:
    rows = [_row(message) for message in messages]
    # Consumed textual markup can leave visible pre-tool prose followed by
    # a marked result. That prose is not the final answer closing the turn.
    for index in range(1, len(rows)):
        if rows[index].channel == "text" and rows[index].results and rows[index - 1].kind == "final":
            rows[index - 1] = _Row("internal")
    rounds: list[tuple[int, int]] = []
    open_turn = start = reasoning = None
    unresolved = False
    channel = ""
    pending: list[str] = []
    received: list[str] = []
    mixed = single_result_row = False
    for index, row in enumerate(rows):
        if row.kind == "user":
            open_turn = index
        elif row.kind == "final":
            open_turn = None

        if row.kind == "reasoning":
            if not pending:
                reasoning = index if reasoning is None else reasoning
                continue
            if row.channel == channel == "responses_raw" and not received:
                # A flat output list can interleave commentary or reasoning
                # with calls before the caller supplies the results.
                continue
        if row.calls and not row.results and pending and not received and row.channel == channel == "responses_raw":
            pending.extend(row.calls)
            unresolved |= len(set(pending)) != len(pending)
            continue
        if row.results and not row.calls and pending and row.channel == channel:
            received.extend(row.results)
            mixed |= row.kind == "mixed"
            ordered = single_result_row or channel == "responses_raw" or channel.startswith("anthropic:")
            if ("" in pending or len(received) > len(pending)
                    or (single_result_row and len(received) != len(pending))
                    or (ordered and received != pending[:len(received)])
                    or Counter(received) - Counter(pending)):
                unresolved = True
            elif len(received) < len(pending):
                continue
            elif start is not None and not mixed:
                rounds.append((start, index + 1))
            pending, received = [], []
        else:
            if pending:
                unresolved = True
                pending, received = [], []
            if row.calls:
                pending = list(row.calls)
                channel = row.channel
                start = reasoning if reasoning is not None and rows[reasoning].channel == channel else index
                mixed = row.kind == "mixed"
                single_result_row = row.single_result_row
                if row.results or (channel != "gemini" and len(set(pending)) != len(pending)):
                    unresolved = True
            elif row.results and row.channel == "text":
                # For consumed textual markup the runtime records only the
                # marked result. It is a complete local step on its own.
                rounds.append((index, index + 1))
            elif row.results:
                unresolved = True
        reasoning = None
    return _Transcript(rows, rounds, open_turn, unresolved or bool(pending))


def has_unresolved_tool_exchange(messages: Sequence[dict]) -> bool:
    """Detect unpaired calls. Also check any provider-owned pending calls at the call site."""
    return _inspect(messages).unresolved


def _dialogue_pair(turn: dict) -> list[dict]:
    return [{"role": role, "content": turn[key]} for role, key in
            (("user", "user"), ("assistant", "assistant_final")) if isinstance(turn.get(key), str) and turn[key]]


def select_dialogue_split(saved_turns: Sequence[dict], policy: ContextPolicy = _DEFAULT_POLICY) -> int:
    """Return the number of old turns to consolidate; the rest is a verbatim suffix."""
    remaining = max(0, policy.dialogue_budget_tokens)
    split = len(saved_turns)
    for _ in range(min(split, 32, max(0, policy.dialogue_max_turns))):
        cost = sum(map(message_tokens, _dialogue_pair(saved_turns[split - 1])))
        if cost > remaining:
            break
        split -= 1
        remaining -= cost
    return split


def _nonnegative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _field(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _usage_counts(usage: Any) -> tuple[int | None, int | None]:
    def get(*keys: str) -> int | None:
        for key in keys:
            value = _nonnegative_int(_field(usage, key))
            if value is not None:
                return value
        return None

    total = get("prompt_tokens", "prompt_token_count", "promptTokenCount", "input_tokens")
    read, write = get("cache_read_input_tokens"), get("cache_creation_input_tokens")
    if total is not None and (read is not None or write is not None):
        return total + (read or 0) + (write or 0), read or 0  # Anthropic cache writes are not hits.
    cached = get(
        "cached_content_token_count",
        "cachedContentTokenCount",
        "cached_input_tokens",
        "cached_tokens",
    )
    if cached is None:
        details = _field(usage, "input_tokens_details") or _field(usage, "prompt_tokens_details")
        cached = _nonnegative_int(_field(details, "cached_tokens"))
    return total, cached


def compose_context(
    messages: Sequence[dict],
    policy: ContextPolicy = _DEFAULT_POLICY,
    *,
    tools: Any = None,
    system_prompt: Any = None,
    model_context_limit: int | None = None,
    usage: Any = None,
    measured_input_tokens: int | None = None,
    measured_cached_tokens: int | None = None,
    measured_uncached_tokens: int | None = None,
) -> ContextComposition:
    """Estimate the live context and its safely reclaimable portion.

    Supply out-of-band system text and tool schemas only if not in messages.
    ``active_tool_tokens`` accounts for the live tool/loop transcript, including
    closed I/O; ``reclaimable_tokens`` is an overlapping measure of closed I/O
    and dialogue beyond the kept suffix. Never count the open turn as savings.
    Provider measurements calibrate the effective total and cache split; an
    unexplained provider premium is not evidence of extra reclaimable content.
    """
    transcript = _inspect(messages)
    system = sum(value_tokens(item) for item in (tools, system_prompt) if item)
    working = continuity = dialogue = tool = reclaimable = 0
    remaining = max(0, policy.dialogue_budget_tokens)
    count = turn_cost = 0
    overflow = False
    seen_directives: set[str] = set()
    for index in range(len(messages) - 1, -1, -1):
        row, size = transcript.rows[index], message_tokens(messages[index])
        closed = transcript.open_turn is None or index < transcript.open_turn
        if row.kind in ("system", "directive"):
            system += size
            if row.kind == "directive":
                if closed and row.channel in seen_directives:
                    reclaimable += size
                seen_directives.add(row.channel)
        elif row.kind == "working":
            working += size
        elif row.kind == "continuity":
            continuity += size
        elif row.kind in ("user", "final", "mixed"):
            dialogue += size
            if closed:
                # Account for dialogue by whole turns, including the boundary.
                turn_cost += size
                if row.kind == "user":
                    overflow |= turn_cost > remaining or count >= min(32, policy.dialogue_max_turns)
                    if overflow:
                        reclaimable += turn_cost
                    else:
                        remaining -= turn_cost
                        count += 1
                    turn_cost = 0
        else:
            tool += size
            if closed:
                reclaimable += size

    provider_total, provider_cached = _usage_counts(usage)
    total = measured_input_tokens if measured_input_tokens is not None else provider_total
    cached = measured_cached_tokens if measured_cached_tokens is not None else provider_cached
    total, cached, uncached = map(_nonnegative_int, (total, cached, measured_uncached_tokens))
    if total is None and cached is not None and uncached is not None:
        total = cached + uncached
    if total is not None:
        if cached is None and uncached is not None:
            cached = max(0, total - uncached)
        if cached is not None:
            cached = min(total, cached)
            uncached = total - cached
    return ContextComposition(
        estimated_total_tokens=system + working + continuity + dialogue + tool,
        system_and_tools_tokens=system,
        working_state_tokens=working,
        continuity_tokens=continuity,
        dialogue_tokens=dialogue,
        active_tool_tokens=tool,
        reclaimable_tokens=0 if transcript.unresolved else reclaimable,
        model_context_limit=_nonnegative_int(model_context_limit) or policy.default_model_context_tokens,
        measured_input_tokens=total,
        measured_cached_tokens=cached,
        measured_uncached_tokens=uncached,
    )


def choose_rebase_action(
    composition: ContextComposition,
    policy: ContextPolicy = _DEFAULT_POLICY,
    *,
    has_unresolved_tool_exchange: bool = False,
    manual_rebase: bool = False,
    idle_minutes: float = 0.0,
    model_context_limit: int | None = None,
) -> RebaseDecision:
    """Apply the single ordered trigger table shared by all callers."""
    if has_unresolved_tool_exchange:
        return RebaseDecision("preserve_protocol", "none", composition)
    if manual_rebase:
        return RebaseDecision("rebase_clean", "manual", composition)
    limit = policy.safety_limit_tokens(model_context_limit or composition.model_context_limit)
    if composition.effective_total_tokens >= limit:
        return RebaseDecision("rebase_required", "model_limit", composition, min(1, policy.working_keep_recent_turns))
    if idle_minutes >= policy.idle_threshold_minutes and composition.reclaimable_tokens >= policy.min_idle_reclaim_tokens:
        return RebaseDecision("rebase_clean", "idle", composition)
    if (composition.effective_total_tokens >= policy.warm_soft_threshold_tokens
            and composition.reclaimable_tokens >= policy.min_warm_reclaim_tokens):
        return RebaseDecision("rebase_working", "warm_reclaim", composition, policy.working_keep_recent_turns)
    return RebaseDecision("append", "none", composition)


def _memory_message(text: str) -> dict:
    # Neutral local messages work with Responses replay and the text adapter.
    return {"role": "user", "content": text, INTERNAL_USER_KEY: True}


def _continuity_message(memory: SessionMemorySnapshot, policy: ContextPolicy) -> dict | None:
    maximum = min(len(memory.chapters), 3, max(0, policy.max_continuity_chapters))
    for count in range(maximum, -1, -1):
        archived = memory.total_archived_chapters + len(memory.chapters) - count
        lines = [chapter.render_prompt_block() for chapter in memory.chapters[len(memory.chapters) - count:]]
        if archived:
            lines.append(f"Older chapters archived: {archived}.")
        if lines:
            message = _memory_message(_CONTINUITY_HEADER + "\n" + "\n\n".join(lines))
            if message_tokens(message) <= policy.continuity_budget_tokens:
                return message
    return None


def build_rebased_context(
    saved_turns: Sequence[dict],
    memory: SessionMemorySnapshot,
    policy: ContextPolicy = _DEFAULT_POLICY,
    *,
    decision: RebaseDecision | None = None,
    live_messages: Sequence[dict] = (),
    system_messages: Sequence[dict] | None = None,
) -> list[dict]:
    """Build fresh local model history. Defaults to a clean rebuild (e.g. chat load).

    Live messages are only used for base system entries, the unsaved open user
    message, and optional complete exchanges in that open turn. Closed-turn
    data comes *only* from saved user/final text and memory cards. Native active
    entries returned here remain in their original format for the caller's
    provider projection. Callers must guard provider-owned pending exchanges
    and regenerate provider-specific runtime directives after a rebuild.
    """
    transcript = _inspect(live_messages)
    if transcript.unresolved or (decision and decision.action in ("append", "preserve_protocol")):
        return list(live_messages)
    base = live_messages if system_messages is None else system_messages
    result = [message for message in base if _row(message).kind == "system"]
    if memory.working_state:
        state = fit_working_state(memory.working_state, policy)
        if not state.is_empty():
            result.append(_memory_message(state.render_prompt_block()))
    continuity = _continuity_message(memory, policy)
    if continuity:
        result.append(continuity)
    for turn in saved_turns[select_dialogue_split(saved_turns, policy):]:
        result.extend(_dialogue_pair(turn))

    if transcript.open_turn is not None:
        result.append(live_messages[transcript.open_turn])
        # A mixed native result row may carry fresh user input. Project just
        # its non-tool blocks and don't replay exchanges across that boundary.
        boundary = transcript.open_turn
        for index in range(transcript.open_turn + 1, len(live_messages)):
            if transcript.rows[index].kind != "mixed":
                continue
            boundary = index
            message = live_messages[index]
            if transcript.rows[index].channel == "gemini":
                fields = [part for part in _blocks(message.get("parts"))
                          if "functionResponse" not in part and "function_response" not in part]
                result.append({"role": "user", "parts": fields})
            else:
                fields = [block for block in _blocks(message.get("content")) if block.get("type") != "tool_result"]
                result.append({"role": "user", "content": fields})
        if decision and decision.action in ("rebase_working", "rebase_required"):
            keep = max(0, min(decision.keep_recent_tool_turns, policy.working_keep_recent_turns))
            budget = policy.working_evidence_budget_tokens
            selected = []
            for start, end in reversed(transcript.rounds):
                if start <= boundary or len(selected) >= keep:
                    break
                messages = live_messages[start:end]
                cost = sum(map(message_tokens, messages))
                if cost > budget:
                    break
                selected.append(messages)
                budget -= cost
            for messages in reversed(selected):
                result.extend(messages)
    return result


@dataclass(frozen=True)
class EmergencyTruncation:
    messages: list[dict]
    dropped_steps: int
    saved_tokens: int
    remaining_tokens: int
    safety_limit_tokens: int

    @property
    def still_over_limit(self) -> bool:
        return self.remaining_tokens >= self.safety_limit_tokens


def truncate_runaway_turn(
    messages: Sequence[dict],
    policy: ContextPolicy = _DEFAULT_POLICY,
    *,
    model_context_limit: int | None = None,
    tools: Any = None,
    system_prompt: Any = None,
    measured_input_tokens: int | None = None,
) -> EmergencyTruncation:
    """Drop oldest complete steps of the open turn, never its latest two.

    No save/consolidation or provider calls. If the protected suffix or fixed
    prefix alone is too large, report ``still_over_limit`` so the caller can
    stop rather than submit an oversized request. Never mutate the input.
    """
    transcript = _inspect(messages)
    limit = policy.safety_limit_tokens(model_context_limit)
    costs = list(map(message_tokens, messages))
    estimated = sum(costs) + sum(value_tokens(item) for item in (tools, system_prompt) if item)
    total = max(estimated, measured_input_tokens or 0)
    dropped: set[int] = set()
    steps = saved = 0
    if total >= limit and transcript.open_turn is not None and not transcript.unresolved:
        eligible = [(start, end) for start, end in transcript.rounds if start > transcript.open_turn]
        for start, end in eligible[:-2]:
            dropped.update(range(start, end))
            steps += 1
            saved += sum(costs[start:end])
            if total - saved < limit:
                break
    return EmergencyTruncation([m for i, m in enumerate(messages) if i not in dropped], steps, saved, total - saved, limit)
