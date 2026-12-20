import json
import logging
from contextlib import closing
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from tools.knowledge import memory_tools, runtime
from tools.knowledge.capabilities.local import SearchLongTermMemoryCapability
from tools.knowledge.config import (
    KnowledgeConfig,
    QdrantConfig,
    QdrantDataCollectionConfig,
)
from tools.knowledge.indexes.long_term_memory import memory_point_id
from tools.knowledge.memory_store import MemoryStore
from tools.knowledge.models import KnowledgeSearchRequest


def test_structured_entries_sync_incrementally_with_real_embedded_qdrant(
    tmp_path, monkeypatch
):
    qdrant = pytest.importorskip("qdrant_client")
    collection = "agent_long_term_memory"
    config = QdrantConfig(
        enabled=True,
        local_path=tmp_path / "db",
        vector_size=8,
        data_collections={
            "long_term_memory": QdrantDataCollectionConfig(
                key="long_term_memory",
                collection=collection,
            )
        },
    )
    monkeypatch.setattr(
        runtime, "load_knowledge_config", lambda **_: KnowledgeConfig(qdrant=config)
    )
    scheduler = runtime.schedule_memory_sync
    threads = []

    def track_sync(path: Path, *ids: str, **kwargs):
        threads.append(scheduler(path, *ids, **kwargs))

    monkeypatch.setattr(runtime, "schedule_memory_sync", track_sync)

    def points():
        thread = threads[-1]
        thread.join(timeout=5)
        assert thread.daemon and not thread.is_alive()
        with closing(qdrant.QdrantClient(path=str(config.local_path))) as client:
            result, _ = client.scroll(collection, with_payload=True)
            return {point.id: point.payload["content"] for point in result}

    state = SimpleNamespace(cwd=tmp_path)
    capability = SearchLongTermMemoryCapability(qdrant_config=config)
    request = KnowledgeSearchRequest("prefer green", cwd=str(tmp_path))
    assert not capability.search(request).items  # No collection yet; must recover.

    first_id = json.loads(memory_tools.memory_save(state, "Prefer green"))["id"]
    first_point_id = memory_point_id("irrelevant-path", 10, first_id)
    assert points() == {first_point_id: "Prefer green"}
    assert capability.search(request).items[0].metadata["id"] == first_id
    assert capability.diagnostics()["qdrant_used"]

    memory_tools.memory_update(state, first_id, content="Prefer teal")
    assert points() == {first_point_id: "Prefer teal"}
    second_id = json.loads(
        memory_tools.memory_save(state, "Prefer violet", supersedes_id=first_id)
    )["id"]
    assert points() == {
        memory_point_id("different-path", 20, second_id): "Prefer violet"
    }
    memory_tools.memory_forget(state, second_id)
    assert points() == {}
    track_sync(
        MemoryStore(tmp_path).path, first_id, second_id
    )  # Late jobs re-read the tombstones.
    assert points() == {}


def test_memory_sync_does_not_open_qdrant_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "load_knowledge_config", lambda **_: KnowledgeConfig())
    attempts = []
    monkeypatch.setattr(
        runtime, "create_qdrant_client", lambda config: attempts.append(config)
    )

    thread = runtime.schedule_memory_sync(MemoryStore(tmp_path).path, "mem_test")
    thread.join(timeout=2)

    assert not attempts
    assert thread.daemon and not thread.is_alive()


def test_unreachable_qdrant_does_not_fail_the_memory_write(
    tmp_path, monkeypatch, caplog
):
    config = QdrantConfig(
        enabled=True,
        data_collections={
            "long_term_memory": QdrantDataCollectionConfig("long_term_memory", "test"),
        },
    )
    monkeypatch.setattr(
        runtime, "load_knowledge_config", lambda **_: KnowledgeConfig(qdrant=config)
    )
    scheduler = runtime.schedule_memory_sync
    threads = []
    monkeypatch.setattr(
        runtime, "schedule_memory_sync", lambda *args, **kwargs: threads.append(scheduler(*args, **kwargs))
    )

    connecting = Event()
    release = Event()

    def unavailable(config):
        connecting.set()
        release.wait(timeout=5)
        raise ConnectionError("fake unreachable Qdrant")

    monkeypatch.setattr(runtime, "create_qdrant_client", unavailable)
    with caplog.at_level(logging.ERROR, logger="tools.knowledge.runtime"):
        try:
            response = json.loads(
                memory_tools.memory_save(
                    SimpleNamespace(cwd=tmp_path), "Still persisted"
                )
            )
            assert connecting.wait(timeout=2)
            assert threads[0].daemon and threads[0].is_alive()
        finally:
            release.set()
            if threads:
                threads[0].join(timeout=2)
    assert response["status"] == "saved"
    assert "Still persisted" in MemoryStore(tmp_path).path.read_text(encoding="utf-8")
    assert "fake unreachable Qdrant" in caplog.text
