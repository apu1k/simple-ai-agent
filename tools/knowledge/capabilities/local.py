from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tools.knowledge.config import QdrantConfig, load_knowledge_config
from tools.knowledge.embeddings import create_embedding_model
from tools.knowledge.embeddings.base import EmbeddingModel
from tools.knowledge.indexes.chat_history import (
    iter_chat_file_records,
    search_chat_history_collection,
)
from tools.knowledge.indexes.long_term_memory import search_long_term_memory_collection
from tools.knowledge.memory_store import is_active_memory, iter_memory_file, memory_path
from tools.knowledge.models import (
    EvidenceBundle,
    EvidenceItem,
    KnowledgeSearchRequest,
    recency_boost,
)
from tools.knowledge.runtime import open_query_client
from tools.knowledge.stores.local import (
    _make_relevant_snippet,
    _match_score,
    _normalize_for_dedup,
    _tokens,
)


class SearchRecentChatsCapability:
    def __init__(
        self,
        qdrant_config: QdrantConfig | None = None,
        qdrant_client: Any | None = None,
        embedding_model: EmbeddingModel | None = None,
    ):
        self.qdrant_config = qdrant_config or load_knowledge_config().qdrant
        self._qdrant_client = qdrant_client
        self._embedding_model = embedding_model
        self._qdrant_failed = False
        self._diagnostics: dict[str, Any] = _initial_diagnostics(self.qdrant_config.enabled)

    def search(self, request: KnowledgeSearchRequest) -> EvidenceBundle:
        self._diagnostics = _initial_diagnostics(self.qdrant_config.enabled)
        if self.qdrant_config.enabled and not self._qdrant_failed:
            self._diagnostics["qdrant_attempted"] = True
            items = self._search_qdrant(request)
            if items:
                self._diagnostics["qdrant_used"] = True
                return _bundle_chat_items(items)

        self._diagnostics["fallback_used"] = True
        return _search_local_chat_history(request)

    def diagnostics(self) -> dict[str, Any]:
        return dict(self._diagnostics)

    def _search_qdrant(self, request: KnowledgeSearchRequest) -> list[EvidenceItem]:
        try:
            client_context = (
                nullcontext(self._qdrant_client) if self._qdrant_client is not None
                else open_query_client(self.qdrant_config)
            )
            with client_context as client:
                return search_chat_history_collection(
                    client=client,
                    config=self.qdrant_config,
                    query=request.query,
                    embedding_model=self._get_embedding_model(),
                    limit=int(request.max_results),
                    since_days=request.since_days,
                )
        except Exception as exc:  # noqa: BLE001 - vector retrieval is best effort
            # The vector collection may not be indexed yet. Keep the capability
            # useful by falling back to the local keyword store.
            self._diagnostics["qdrant_error"] = str(exc)
            self._qdrant_failed = True
            return []

    def _get_embedding_model(self) -> EmbeddingModel:
        if self._embedding_model is None:
            self._embedding_model = create_embedding_model(self.qdrant_config)
        return self._embedding_model


def _search_local_chat_history(request: KnowledgeSearchRequest) -> EvidenceBundle:
    root = Path(request.cwd) / ".agent_chat_history"
    now = datetime.now(UTC)
    query_tokens = _tokens(request.query)
    ranked: dict[str, tuple[float, EvidenceItem]] = {}
    for path, line, parsed in iter_chat_file_records(root):
        metadata = parsed["metadata"]
        boost = recency_boost(metadata, request.since_days, now)
        if boost is None:
            continue
        score = _match_score(request.query, query_tokens, parsed["searchable_content"])
        if score <= 0:
            continue
        content = _make_relevant_snippet(parsed["display_content"], request.query, query_tokens)
        # Original/working streams can repeat a turn. Keep the best occurrence
        # after filtering, so an old duplicate cannot hide the newer one.
        key = _normalize_for_dedup(content)
        rank = score + boost
        previous = ranked.get(key)
        if previous is not None and previous[0] >= rank:
            continue
        ranked[key] = (rank, EvidenceItem(
            type="chat_match",
            source="chat_history",
            title=f"{path}:{line}",
            content=content,
            confidence=score,
            metadata={**metadata, "path": str(path), "line": line, "score": score},
        ))
    return _bundle_chat_items(_top_items(list(ranked.values()), request.max_results))


def _bundle_chat_items(items: list[EvidenceItem]) -> EvidenceBundle:
    return EvidenceBundle(
        capability_id="search.recent_chats",
        source="chat_history",
        status="success",
        confidence=max((item.confidence for item in items), default=0.0),
        items=items,
    )


class SearchLongTermMemoryCapability:
    def __init__(
        self,
        qdrant_config: QdrantConfig | None = None,
        qdrant_client: Any | None = None,
        embedding_model: EmbeddingModel | None = None,
    ):
        self.qdrant_config = qdrant_config or load_knowledge_config().qdrant
        self._qdrant_client = qdrant_client
        self._embedding_model = embedding_model
        self._diagnostics: dict[str, Any] = _initial_diagnostics(self.qdrant_config.enabled)

    def search(self, request: KnowledgeSearchRequest) -> EvidenceBundle:
        self._diagnostics = _initial_diagnostics(self.qdrant_config.enabled)
        if self.qdrant_config.enabled:
            self._diagnostics["qdrant_attempted"] = True
            items = self._search_qdrant(request)
            if items:
                self._diagnostics["qdrant_used"] = True
                return _bundle_memory_items(items)

        self._diagnostics["fallback_used"] = True
        return _search_local_long_term_memory(request)

    def diagnostics(self) -> dict[str, Any]:
        return dict(self._diagnostics)

    def _search_qdrant(self, request: KnowledgeSearchRequest) -> list[EvidenceItem]:
        try:
            client_context = (
                nullcontext(self._qdrant_client) if self._qdrant_client is not None
                else open_query_client(self.qdrant_config)
            )
            with client_context as client:
                return search_long_term_memory_collection(
                    client=client,
                    config=self.qdrant_config,
                    query=request.query,
                    embedding_model=self._get_embedding_model(),
                    limit=int(request.max_results),
                    since_days=request.since_days,
                    category=request.category,
                    path=memory_path(Path(request.cwd)),
                )
        except Exception as exc:  # noqa: BLE001 - vector retrieval is best effort
            # The vector collection may not be indexed yet. Keep the capability
            # useful by falling back to the local keyword store.
            self._diagnostics["qdrant_error"] = str(exc)
            return []

    def _get_embedding_model(self) -> EmbeddingModel:
        if self._embedding_model is None:
            self._embedding_model = create_embedding_model(self.qdrant_config)
        return self._embedding_model


def _search_local_long_term_memory(request: KnowledgeSearchRequest) -> EvidenceBundle:
    path = memory_path(Path(request.cwd))
    now = datetime.now(UTC)
    query_tokens = _tokens(request.query)
    ranked: list[tuple[float, EvidenceItem]] = []
    for line, content, metadata in iter_memory_file(path):
        if not is_active_memory(metadata):
            continue
        if request.category is not None and metadata.get("category") != request.category:
            continue
        boost = recency_boost(metadata, request.since_days, now)
        if boost is None:
            continue
        score = _match_score(request.query, query_tokens, content)
        if score <= 0:
            continue
        ranked.append((score + boost, EvidenceItem(
            type="memory_match",
            source="long_term_memory",
            title=f"{path}:{line}",
            content=content,
            confidence=score,
            metadata={**metadata, "path": str(path), "line": line, "score": score},
        )))
    return _bundle_memory_items(_top_items(ranked, request.max_results))


def _top_items(ranked: list[tuple[float, EvidenceItem]], limit: int) -> list[EvidenceItem]:
    ranked.sort(key=lambda hit: hit[0], reverse=True)
    return [item for _, item in ranked[:int(limit)]]


def _bundle_memory_items(items: list[EvidenceItem]) -> EvidenceBundle:
    return EvidenceBundle(
        capability_id="search.long_term_memory",
        source="long_term_memory",
        status="success",
        confidence=max((item.confidence for item in items), default=0.0),
        items=items,
    )


def _initial_diagnostics(qdrant_enabled: bool) -> dict[str, Any]:
    return {
        "qdrant_enabled": qdrant_enabled,
        "qdrant_attempted": False,
        "qdrant_used": False,
        "fallback_used": False,
        "qdrant_error": None,
    }
