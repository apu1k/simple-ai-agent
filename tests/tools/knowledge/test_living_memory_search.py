import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tools.knowledge.capabilities.local import (
    SearchLongTermMemoryCapability,
    SearchRecentChatsCapability,
)
from tools.knowledge.config import QdrantConfig, QdrantDataCollectionConfig
from tools.knowledge.embeddings.hashing import HashingEmbeddingModel
from tools.knowledge.indexes.long_term_memory import build_long_term_memory_points
from tools.knowledge.memory_store import MemoryStore
from tools.knowledge.models import KnowledgeSearchRequest


def _qdrant_config(key: str) -> QdrantConfig:
    return QdrantConfig(
        enabled=True,
        vector_size=8,
        data_collections={key: QdrantDataCollectionConfig(key=key, collection=key)},
    )


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _write_lines(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )


class VectorResults:
    def __init__(self, results):
        self.results = results

    def query_points(self, collection_name, query, limit, with_payload):
        return SimpleNamespace(points=self.results[:limit])


def test_local_memory_filters_then_reranks_before_limiting(tmp_path):
    path = MemoryStore(tmp_path).path
    _write_lines(
        path,
        [
            {
                "content": "Old deploy decision",
                "created_at": _days_ago(120),
                "category": "decision",
            },
            {
                "content": "Forgotten deploy decision",
                "active": False,
                "category": "decision",
            },
            {
                "content": "Superseded deploy decision",
                "superseded_by": "mem_new",
                "category": "decision",
            },
            {"content": "Deploy tools", "created_at": _days_ago(0), "category": "fact"},
            {
                "content": "Legacy deploy decision",
                "category": "decision",
                "created_at": "unknown",
            },
            {
                "content": "New deploy decision",
                "created_at": _days_ago(120),
                "updated_at": _days_ago(0),
                "category": "decision",
            },
            {
                "content": "Weak decision",
                "created_at": _days_ago(0),
                "category": "decision",
            },
        ],
    )
    capability = SearchLongTermMemoryCapability(qdrant_config=QdrantConfig())
    request = KnowledgeSearchRequest(
        "deploy decision", cwd=str(tmp_path), category="decision", since_days=10
    )

    assert [item.content for item in capability.search(request).items] == [
        "New deploy decision",
        "Legacy deploy decision",
        "Weak decision",
    ]
    assert [
        item.content
        for item in capability.search(replace(request, max_results=1)).items
    ] == ["New deploy decision"]


def test_local_chat_filters_and_ranks_newest_eligible_duplicate(tmp_path):
    path = tmp_path / ".agent_chat_history" / "turns_original.jsonl"
    _write_lines(
        path,
        [
            {"user": "Deploy the project", "created_at": _days_ago(100)},
            {"user": "Deploy the old project", "created_at": _days_ago(100)},
            {"user": "Deploy legacy project"},
            {"user": "Deploy the project", "created_at": _days_ago(0)},
            {"user": "A different project", "created_at": _days_ago(0)},
        ],
    )
    capability = SearchRecentChatsCapability(qdrant_config=QdrantConfig())
    request = KnowledgeSearchRequest(
        "deploy project",
        cwd=str(tmp_path),
        since_days=7,
        max_results=2,
        category="fact",
    )

    items = capability.search(request).items
    assert [item.content for item in items] == [
        "User: Deploy the project",
        "User: Deploy legacy project",
    ]
    assert items[0].metadata["line"] == 4


@pytest.mark.parametrize("key", ["chat_history", "long_term_memory"])
@pytest.mark.parametrize("distance", ["Cosine", "Euclid"])
def test_qdrant_ranks_recent_near_ties_without_overriding_semantic_score(
    tmp_path, key, distance
):
    capability_type = (
        SearchRecentChatsCapability
        if key == "chat_history"
        else SearchLongTermMemoryCapability
    )
    results = []
    for label, score, days in [
        ("strong old", 0.90, 120),
        ("old", 0.80, 120),
        ("recent", 0.78, 1),
        ("weak recent", 0.60, 1),
    ]:
        results.append(
            {
                "score": 1.0 - score if distance == "Euclid" else score,
                "payload": {
                    "index_kind": "evidence_collection",
                    "source_key": key,
                    "content": label,
                    "metadata": {"created_at": _days_ago(days), "category": "decision"},
                },
            }
        )
    results.insert(
        0,
        {
            "score": 0.01 if distance == "Euclid" else 0.99,
            "payload": {
                "index_kind": "evidence_collection",
                "source_key": key,
                "content": "other category",
                "metadata": {},
            },
        },
    )
    capability = capability_type(
        qdrant_config=replace(_qdrant_config(key), distance=distance),
        qdrant_client=VectorResults(results),
        embedding_model=HashingEmbeddingModel(dimensions=8),
    )
    request = KnowledgeSearchRequest(
        "context", cwd=str(tmp_path), max_results=3, category="decision"
    )

    expected = ["strong old", "recent", "old"]
    if key == "chat_history":
        expected = ["other category", "strong old", "recent"]
    assert [item.content for item in capability.search(request).items] == expected
    items = capability.search(replace(request, since_days=7)).items
    expected = ["recent", "weak recent"]
    if key == "chat_history":
        expected.insert(0, "other category")
    assert [item.content for item in items] == expected


def test_stale_qdrant_snapshot_cannot_return_forgotten_superseded_or_outdated_content(
    tmp_path,
):
    store = MemoryStore(tmp_path)
    forgotten = store.save("Forgotten deploy approach", "decision")
    superseded = store.save("Superseded deploy approach", "decision")
    edited = store.save("Outdated deploy approach", "decision")
    store.save("Current deploy approach", "decision")
    config = _qdrant_config("long_term_memory")
    model = HashingEmbeddingModel(dimensions=8)
    points = build_long_term_memory_points(
        store.path, config.data_collections["long_term_memory"], model
    )
    payloads = [point["payload"] for point in points]
    # A stale path:line hit from a previous index format must also be checked.
    payloads[0]["metadata"].pop("id")
    client = VectorResults([{"payload": payload, "score": 0.9} for payload in payloads])

    store.forget(forgotten)
    store.save("Replacement deploy approach", "decision", supersedes_id=superseded)
    store.update(edited, content="Revised deploy approach")
    rebuilt = build_long_term_memory_points(
        store.path, config.data_collections["long_term_memory"], model
    )
    assert {point["payload"]["content"] for point in rebuilt} == {
        "Revised deploy approach",
        "Current deploy approach",
        "Replacement deploy approach",
    }
    capability = SearchLongTermMemoryCapability(config, client, model)
    bundle = capability.search(
        KnowledgeSearchRequest("deploy", cwd=str(tmp_path), category="decision")
    )

    assert capability.diagnostics()["qdrant_used"]
    assert [item.content for item in bundle.items] == ["Current deploy approach"]
