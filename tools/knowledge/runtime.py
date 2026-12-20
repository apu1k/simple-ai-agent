from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from tools.knowledge.config import QdrantConfig, load_knowledge_config
from tools.knowledge.embeddings.factory import create_embedding_model
from tools.knowledge.indexes.chat_history import index_chat_history_turn
from tools.knowledge.indexes.long_term_memory import (
    DEFAULT_MEMORY_SOURCE_KEY,
    sync_long_term_memory_entry,
)
from tools.knowledge.stores.qdrant import create_qdrant_client

_LOGGER = logging.getLogger(__name__)
_KNOWLEDGE_WORK_LOCK = threading.Lock()


def warmup_embeddings(config: QdrantConfig | None = None) -> bool:
    """Synchronously load and exercise the configured embedding backend."""
    qdrant_config = config or load_knowledge_config().qdrant
    if not qdrant_config.enabled:
        return False

    with _KNOWLEDGE_WORK_LOCK:
        create_embedding_model(qdrant_config).embed_text("embedding warmup")
    return True


def index_persisted_chat_turn(
    path: Path,
    session_id: str,
    turn_index: int,
    config: QdrantConfig | None = None,
) -> int:
    """Synchronously index one persisted chat turn into Qdrant."""
    qdrant_config = config or load_knowledge_config().qdrant
    if not qdrant_config.enabled:
        return 0

    with _KNOWLEDGE_WORK_LOCK:
        embedding_model = create_embedding_model(qdrant_config)
        client = create_qdrant_client(qdrant_config)
        try:
            return index_chat_history_turn(
                client=client,
                config=qdrant_config,
                path=path,
                session_id=session_id,
                turn_index=turn_index,
                embedding_model=embedding_model,
            )
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()


def start_embedding_warmup(*, data_root: Path) -> threading.Thread:
    """Start non-blocking embedding warmup in a daemon thread."""
    return _start_daemon(
        name="knowledge-embedding-warmup",
        action=lambda: warmup_embeddings(load_knowledge_config(data_root=data_root).qdrant),
    )


def schedule_chat_turn_index(
    path: Path,
    session_id: str,
    turn_index: int,
    *,
    data_root: Path | None = None,
) -> threading.Thread:
    """Schedule non-blocking incremental indexing for one persisted turn."""
    def index() -> int:
        config = load_knowledge_config(data_root=data_root).qdrant
        return index_persisted_chat_turn(path, session_id, turn_index, config)

    return _start_daemon(name=f"knowledge-chat-index-{session_id[:8]}-{turn_index}", action=index)


@contextmanager
def open_query_client(config: QdrantConfig) -> Iterator[Any]:
    """Close embedded Qdrant before the next read or background write."""
    with _KNOWLEDGE_WORK_LOCK if config.mode == "local" else nullcontext():
        client = create_qdrant_client(config)
        try:
            yield client
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()


def schedule_memory_sync(path: Path, *memory_ids: str, data_root: Path | None = None) -> threading.Thread:
    """Mirror committed memories into Qdrant without blocking the caller."""
    return _start_daemon(
        name="knowledge-memory-sync",
        action=lambda: _sync_persisted_memories(path, memory_ids, data_root),
    )


def _sync_persisted_memories(path: Path, memory_ids: tuple[str, ...], data_root: Path | None) -> None:
    config = load_knowledge_config(data_root=data_root).qdrant
    if not config.enabled or DEFAULT_MEMORY_SOURCE_KEY not in config.data_collections:
        return

    # Re-read the source under the indexing lock rather than enqueueing stale
    # record snapshots. Even if jobs run out of order, the latest edit wins.
    with _KNOWLEDGE_WORK_LOCK:
        client = create_qdrant_client(config)
        try:
            for memory_id in memory_ids:
                sync_long_term_memory_entry(client, config, path, memory_id)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()


def _start_daemon(name: str, action: Callable[[], object]) -> threading.Thread:
    def run() -> None:
        try:
            action()
        except Exception:
            _LOGGER.exception("Background knowledge task failed: %s", name)

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread
