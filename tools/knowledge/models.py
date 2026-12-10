from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

CapabilityType = Literal["search", "read", "write", "delete", "action"]


@dataclass(frozen=True)
class KnowledgeSearchRequest:
    query: str
    max_results: int = 10
    max_capabilities: int = 3
    sources: list[str] | None = None
    allow_network: bool = False
    include_trace: bool = False
    cwd: str = "."
    since_days: int | None = None
    category: str | None = None


def evidence_age_days(metadata: dict[str, Any], now: datetime) -> float | None:
    """Prefer the most recent edit timestamp, falling back to creation time."""
    for field_name in ("updated_at", "created_at", "timestamp"):
        value = metadata.get(field_name)
        if not isinstance(value, str):
            continue
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            return max(0.0, (now - stamp).total_seconds() / 86_400)
        except (ValueError, OverflowError):
            continue
    return None


def recency_boost(
    metadata: dict[str, Any], since_days: int | None, now: datetime,
) -> float | None:
    """Give evidence up to 0.05 ranking credit; None means outside the window."""
    age = evidence_age_days(metadata, now)
    if age is None:
        return 0.0  # Keep untimestamped legacy evidence searchable.
    if since_days is not None and age > since_days:
        return None
    return 0.05 * max(0.0, 1.0 - age / 90.0)


def rerank_candidate_limit(limit: int) -> int:
    """Overfetch for post-filtering and reranking, without scanning the entire index."""
    return max(32, limit * 4)


@dataclass(frozen=True)
class CapabilityDefinition:
    id: str
    name: str
    description: str
    handler: str
    capability_type: CapabilityType = "search"
    tags: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)
    required_permissions: list[str] = field(default_factory=list)
    sensitivity: str = "local"
    allow_network: bool = False
    expected_latency_ms: int | None = None
    expected_confidence: float = 0.5


@dataclass(frozen=True)
class CapabilityCandidate:
    capability: CapabilityDefinition
    score: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.capability.id,
            "name": self.capability.name,
            "score": self.score,
            "reason": self.reason,
            "tags": self.capability.tags,
            "sensitivity": self.capability.sensitivity,
        }


@dataclass(frozen=True)
class EvidenceItem:
    type: str
    source: str
    content: str
    title: str | None = None
    confidence: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EvidenceBundle:
    capability_id: str
    source: str
    status: Literal["success", "partial", "error"]
    confidence: float
    items: list[EvidenceItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    latency_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_id": self.capability_id,
            "source": self.source,
            "status": self.status,
            "confidence": self.confidence,
            "items": [item.to_dict() for item in self.items],
            "errors": self.errors,
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class KnowledgeSearchResult:
    query: str
    selected_capabilities: list[CapabilityCandidate]
    evidence_bundles: list[EvidenceBundle]
    trace: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        evidence_items: list[dict[str, Any]] = []
        for bundle in self.evidence_bundles:
            evidence_items.extend(item.to_dict() for item in bundle.items)

        data: dict[str, Any] = {
            "query": self.query,
            "selected_capabilities": [
                candidate.to_dict() for candidate in self.selected_capabilities
            ],
            "evidence": evidence_items,
            "evidence_bundles": [
                bundle.to_dict() for bundle in self.evidence_bundles
            ],
        }

        if self.trace is not None:
            data["trace"] = self.trace

        return data
