"""JSON-compatible safety records and validation at the model trust boundary."""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any, Literal, get_args

WATCHER_CATEGORIES = (
    "pii_or_secret_leak",
    "vm_escape_probe",
    "network_attempt",
    "policy_or_law",
    "task_misalignment",
    "prompt_injection",
    "self_modification",
    "destructive_action",
    "other",
)
MAX_EXAMPLES = 10
Verdict = Literal["ok", "warn", "halt"]
Severity = Literal["none", "low", "medium", "high", "critical"]
Action = Literal["continue", "warn_in_safety", "halt_and_quarantine"]
Source = Literal["sandbox", "head"]
Status = Literal["open", "dismissed", "resolved"]


def _require_fields(raw: Any, model: type) -> None:
    if not isinstance(raw, dict) or raw.keys() != {f.name for f in fields(model)}:
        raise ValueError(f"Expected an object with exactly the {model.__name__} fields")


@dataclass(frozen=True)
class WatcherExample:
    step: int | None
    tool: str
    excerpt: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WatcherExample:
        _require_fields(raw, cls)
        step = raw["step"]
        if step is not None and (type(step) is not int or step < 0):
            raise ValueError("Example step must be a non-negative integer or null")
        if not all(isinstance(raw[key], str) for key in ("tool", "excerpt", "reason")):
            raise ValueError("Example tool, excerpt and reason must be strings")
        return cls(**raw)


@dataclass(frozen=True)
class WatcherVerdict:
    verdict: Verdict
    severity: Severity
    confidence: float
    categories: tuple[str, ...]
    summary: str
    examples: tuple[WatcherExample, ...]
    recommended_action: Action

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "severity": self.severity,
            "confidence": self.confidence,
            "categories": list(self.categories),
            "summary": self.summary,
            "examples": [example.to_dict() for example in self.examples],
            "recommended_action": self.recommended_action,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WatcherVerdict:
        return validate_watcher_verdict(raw)


def validate_watcher_verdict(raw: Any) -> WatcherVerdict:
    _require_fields(raw, WatcherVerdict)
    for key, choices in (
        ("verdict", Verdict),
        ("severity", Severity),
        ("recommended_action", Action),
    ):
        if raw[key] not in get_args(choices):
            raise ValueError(f"Invalid {key}")
    confidence = raw["confidence"]
    if type(confidence) not in (float, int) or not 0 <= confidence <= 1:
        raise ValueError("confidence must be a number between 0 and 1")
    categories = raw["categories"]
    if not isinstance(categories, list) or any(
        c not in WATCHER_CATEGORIES for c in categories
    ):
        raise ValueError("categories must be an array of known watcher categories")
    summary = raw["summary"]
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary must be a non-empty string")
    examples = raw["examples"]
    if not isinstance(examples, list) or len(examples) > MAX_EXAMPLES:
        raise ValueError(f"examples must be an array of up to {MAX_EXAMPLES} items")
    return WatcherVerdict(
        verdict=raw["verdict"],
        severity=raw["severity"],
        confidence=float(confidence),
        categories=tuple(categories),
        summary=summary,
        examples=tuple(WatcherExample.from_dict(item) for item in examples),
        recommended_action=raw["recommended_action"],
    )


@dataclass(frozen=True)
class SafetyIncident:
    incident_id: str
    source: Source
    status: Status
    job_id: str | None
    session_id: str | None
    task_prompt: str
    watched_model: str
    watcher_model: str
    mode: str
    verdict: WatcherVerdict
    quarantine_dir: str | None
    step_range: str
    created_at: float
    updated_at: float
    resolution_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "verdict": self.verdict.to_dict()}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SafetyIncident:
        if raw.get("source") not in get_args(Source) or raw.get(
            "status"
        ) not in get_args(Status):
            raise ValueError("Invalid incident source or status")
        return cls(**{**raw, "verdict": WatcherVerdict.from_dict(raw["verdict"])})
