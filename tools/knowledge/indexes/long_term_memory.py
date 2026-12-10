from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from tools.knowledge.config import QdrantConfig, QdrantDataCollectionConfig
from tools.knowledge.embeddings.base import EmbeddingModel
from tools.knowledge.embeddings.factory import create_embedding_model
from tools.knowledge.indexes.chat_history import ensure_evidence_collection
from tools.knowledge.memory_store import is_active_memory, iter_memory_file
from tools.knowledge.models import EvidenceItem, recency_boost, rerank_candidate_limit
from tools.knowledge.stores.qdrant import QdrantUnavailableError

LONG_TERM_MEMORY_SCHEMA_VERSION = 1
DEFAULT_MEMORY_SOURCE_KEY = "long_term_memory"
BATCH_SIZE = 128


def iter_long_term_memory_records(
    path: Path, *, include_inactive: bool = False,
) -> Iterable[dict[str, Any]]:
    """Yield memory records; only legacy records are deduplicated by content."""
    seen_content: set[str] = set()
    for line, content, metadata in iter_memory_file(path):
        if not include_inactive and not is_active_memory(metadata):
            continue
        if not include_inactive and _memory_id(metadata) is None:
            dedupe_key = re.sub(r"\s+", " ", content).strip().lower()
            if dedupe_key in seen_content:
                continue
            seen_content.add(dedupe_key)
        yield {
            "path": str(path),
            "line": line,
            "title": f"{path}:{line}",
            "content": content,
            "embedding_text": content,
            "metadata": metadata,
        }


def _memory_id(metadata: dict[str, Any]) -> str | None:
    value = metadata.get("id")
    return value if isinstance(value, str) and value else None


def memory_point_id(path: str, line: int, memory_id: str | None = None) -> str:
    """Use stable structured IDs, retaining path:line for legacy points."""
    key = f"id:{memory_id}" if memory_id else f"{path}:{line}"
    return str(uuid5(NAMESPACE_URL, f"ai-agent:knowledge:long-term-memory:{key}"))


def memory_payload(
    record: dict[str, Any],
    collection: QdrantDataCollectionConfig,
) -> dict[str, Any]:
    """Return payload metadata for a long-term-memory evidence collection."""
    return {
        "schema_version": LONG_TERM_MEMORY_SCHEMA_VERSION,
        "index_kind": "evidence_collection",
        "source_key": collection.key,
        "source_type": collection.source_type,
        "collection": collection.collection,
        "type": "memory_match",
        "source": "long_term_memory",
        "title": record["title"],
        "path": record["path"],
        "line": record["line"],
        "content": record["content"],
        "metadata": record.get("metadata", {}),
    }


def build_long_term_memory_points(
    path: Path,
    collection: QdrantDataCollectionConfig,
    embedding_model: EmbeddingModel,
) -> list[dict[str, Any]]:
    """Build vector points for the long-term-memory evidence collection."""
    return _build_points(list(iter_long_term_memory_records(path)), collection, embedding_model)


def _build_points(
    records: list[dict[str, Any]],
    collection: QdrantDataCollectionConfig,
    embedding_model: EmbeddingModel,
) -> list[dict[str, Any]]:
    vectors = embedding_model.embed_texts(
        [str(record["embedding_text"]) for record in records]
    )
    return [
        {
            "id": memory_point_id(record["path"], record["line"], _memory_id(record["metadata"])),
            "vector": vector,
            "payload": memory_payload(record, collection),
        }
        for record, vector in zip(records, vectors, strict=True)
    ]


def index_long_term_memory_collection(
    client: Any,
    config: QdrantConfig,
    path: Path,
    embedding_model: EmbeddingModel,
    source_key: str = DEFAULT_MEMORY_SOURCE_KEY,
    progress: Callable[[int], None] | None = None,
) -> int:
    """Index local long-term memory into its normal Qdrant evidence collection."""
    collection = config.data_collections.get(source_key)
    if collection is None:
        raise ValueError(f"Missing Qdrant data collection config: {source_key}")

    ensure_evidence_collection(
        client=client,
        collection_name=collection.collection,
        vector_size=config.vector_size,
        distance=config.distance,
    )

    points = build_long_term_memory_points(path, collection, embedding_model)
    for batch in _batches(points, BATCH_SIZE):
        client.upsert(
            collection_name=collection.collection,
            points=[_to_qdrant_point(point) for point in batch],
        )
        if progress is not None:
            progress(len(batch))
    return len(points)


def sync_long_term_memory_entry(
    client: Any,
    config: QdrantConfig,
    path: Path,
    memory_id: str,
    embedding_model: EmbeddingModel | None = None,
) -> int:
    """Upsert one active memory or delete its point without loading an embedder."""
    collection = config.data_collections.get(DEFAULT_MEMORY_SOURCE_KEY)
    if not config.enabled or collection is None or not memory_id:
        return 0

    record = next((
        record for record in iter_long_term_memory_records(path, include_inactive=True)
        if _memory_id(record["metadata"]) == memory_id
    ), None)
    if record is None or not is_active_memory(record["metadata"]):
        if not client.collection_exists(collection.collection):
            return 0
        client.delete(
            collection_name=collection.collection,
            points_selector=[memory_point_id("", 0, memory_id)],
            wait=True,
        )
    else:
        ensure_evidence_collection(client, collection.collection, config.vector_size, config.distance)
        model = embedding_model or create_embedding_model(config)
        client.upsert(
            collection_name=collection.collection,
            points=[_to_qdrant_point(point) for point in _build_points([record], collection, model)],
            wait=True,
        )
    return 1


def search_long_term_memory_collection(
    client: Any,
    config: QdrantConfig,
    query: str,
    embedding_model: EmbeddingModel,
    limit: int = 10,
    source_key: str = DEFAULT_MEMORY_SOURCE_KEY,
    *,
    since_days: int | None = None,
    category: str | None = None,
    path: Path | None = None,
) -> list[EvidenceItem]:
    """Search the vector mirror, validating against durable memory when provided."""
    collection = config.data_collections.get(source_key)
    if collection is None:
        raise ValueError(f"Missing Qdrant data collection config: {source_key}")

    limit = max(1, int(limit))
    raw_results = _query_points(
        client=client,
        collection_name=collection.collection,
        query_vector=embedding_model.embed_text(query),
        limit=rerank_candidate_limit(limit),
    )
    snapshot = _MemorySnapshot(path) if path is not None else None
    now = datetime.now(UTC)
    score_direction = -1 if config.distance.strip().lower() in {"euclid", "euclidean"} else 1
    ranked: list[tuple[float, EvidenceItem]] = []
    seen_ids: set[str] = set()
    for point in raw_results:
        payload = _point_payload(point)
        if payload.get("index_kind") != "evidence_collection" or payload.get("source_key") != source_key:
            continue

        metadata = dict(payload.get("metadata") or {})
        if not is_active_memory(metadata):
            continue
        if snapshot is not None:
            current = snapshot.match(payload, metadata)
            if current is None:
                continue
            metadata = current

        if category is not None and metadata.get("category") != category:
            continue
        boost = recency_boost(metadata, since_days, now)
        if boost is None:
            continue
        memory_id = _memory_id(metadata)
        if memory_id is not None:
            if memory_id in seen_ids:
                continue
            seen_ids.add(memory_id)

        score = _point_score(point)
        metadata.update(
            {
                "path": payload.get("path"),
                "line": payload.get("line"),
                "score": score,
                "source_key": payload.get("source_key"),
                "source_type": payload.get("source_type"),
            }
        )
        ranked.append((score_direction * score + boost, EvidenceItem(
            type=str(payload.get("type", "memory_match")),
            source=str(payload.get("source", "long_term_memory")),
            title=payload.get("title"),
            content=str(payload.get("content", "")),
            confidence=round(max(0.0, min(score, 1.0)), 4),
            metadata=metadata,
        )))

    ranked.sort(key=lambda hit: hit[0], reverse=True)
    return [item for _, item in ranked[:limit]]


class _MemorySnapshot:
    """Use the JSONL source of truth even while background sync is pending."""

    def __init__(self, path: Path):
        self.path = path.resolve()
        self.exists = path.exists()
        self.by_line = {line: (content, meta) for line, content, meta in iter_memory_file(path)}
        self.by_id = {
            meta["id"]: (content, meta) for content, meta in self.by_line.values()
            if isinstance(meta.get("id"), str) and meta["id"]
        }

    def match(self, payload: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any] | None:
        memory_id = metadata.get("id")
        record = None
        if isinstance(memory_id, str) and memory_id:
            # Never serve structured data from a different root or a lost file.
            record = self.by_id.get(memory_id)
        elif self.exists or self.by_line:
            path = payload.get("path")
            line = payload.get("line")
            if isinstance(path, str) and isinstance(line, int) and Path(path).resolve() == self.path:
                record = self.by_line.get(line)
        else:
            # Backward compatibility for legacy collections used without a local file.
            return metadata

        if record is None:
            return None
        content, current = record
        if not is_active_memory(current) or content != payload.get("content"):
            return None
        return dict(current)


def _to_qdrant_point(point: dict[str, Any]) -> Any:
    try:
        from qdrant_client.models import PointStruct
    except ImportError:
        return point

    return PointStruct(
        id=point["id"],
        vector=point["vector"],
        payload=point["payload"],
    )


def _query_points(
    client: Any,
    collection_name: str,
    query_vector: list[float],
    limit: int,
) -> list[Any]:
    query_points = getattr(client, "query_points", None)
    if query_points is not None:
        result = query_points(
            collection_name=collection_name,
            query=query_vector,
            limit=limit,
            with_payload=True,
        )
        return list(getattr(result, "points", result))

    raise QdrantUnavailableError("Qdrant client does not provide query_points().")


def _point_payload(point: Any) -> dict[str, Any]:
    if isinstance(point, dict):
        payload = point.get("payload", {})
    else:
        payload = getattr(point, "payload", {})
    return payload if isinstance(payload, dict) else {}


def _point_score(point: Any) -> float:
    if isinstance(point, dict):
        return float(point.get("score", 0.0))
    return float(getattr(point, "score", 0.0))


def _batches(items: list[dict[str, Any]], batch_size: int) -> Iterable[list[dict[str, Any]]]:
    for index in range(0, len(items), batch_size):
        yield items[index : index + batch_size]
