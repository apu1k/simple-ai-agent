from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runtime.state import runtime_data_root
from tools._base import tool
from tools.knowledge.config import QdrantConfig, load_knowledge_config
from tools.knowledge.engine import KnowledgeEngine
from tools.knowledge.executor import CapabilityExecutor
from tools.knowledge.memory_store import MEMORY_CATEGORIES, normalize_category
from tools.knowledge.models import KnowledgeSearchRequest
from tools.knowledge.registry import (
    DEFAULT_CAPABILITIES_DIR,
    CapabilityRegistry,
    load_capability_definitions,
)
from tools.knowledge.runtime import open_query_client
from tools.knowledge.synthesizer import KnowledgeSynthesizer


class _EmbeddedRouterClient:
    """Don't let the cached router hold an exclusive embedded Qdrant lock."""

    def __init__(self, config: QdrantConfig):
        self.config = config

    def query_points(self, **kwargs: Any) -> Any:
        with open_query_client(self.config) as client:
            return client.query_points(**kwargs)


def _knowledge_engine(data_root: Path, qdrant: QdrantConfig) -> KnowledgeEngine:
    return KnowledgeEngine(
        registry=CapabilityRegistry(
            capabilities=load_capability_definitions(data_root / DEFAULT_CAPABILITIES_DIR),
            qdrant_config=qdrant,
            qdrant_client=_EmbeddedRouterClient(qdrant) if qdrant.mode == "local" else None,
        ),
        executor=CapabilityExecutor(qdrant_config=qdrant),
    )


@tool(
    description=(
        "Search the agent knowledge engine. This is the unified entry point for "
        "searching memories, previous chats, and future knowledge sources. "
        "Can return raw evidence, a compact cited synthesis, or both."
    ),
    params={
        "query": "Natural language search query.",
        "sources": {
            "type": "string",
            "description": (
                "Optional comma-separated source filter. Examples: "
                "'memory', 'chats', 'search.long_term_memory', 'search.recent_chats'."
            ),
            "default": None,
        },
        "max_results": {
            "type": "integer",
            "description": "Maximum evidence items per capability.",
            "minimum": 1,
            "default": 10,
        },
        "max_capabilities": {
            "type": "integer",
            "description": "Maximum capabilities to execute.",
            "minimum": 1,
            "default": 3,
        },
        "include_trace": {
            "type": "boolean",
            "description": "Whether to include routing/debug trace.",
            "default": False,
        },
        "allow_network": {
            "type": "boolean",
            "description": "Whether network-backed capabilities may run.",
            "default": False,
        },
        "since_days": {
            "type": "integer",
            "minimum": 1,
            "description": "Only include chats/memories from the last N days when dated.",
            "default": None,
        },
        "category": {
            "type": "string",
            "enum": list(MEMORY_CATEGORIES),
            "description": "Optional category for durable memory matches; does not filter chats.",
            "default": None,
        },
        "response_mode": {
            "type": "string",
            "enum": ["synthesized", "raw", "both"],
            "description": (
                "Use 'synthesized' for normal knowledge searches. Use 'raw' only "
                "when exact source text or synthesis debugging is required. Use "
                "'both' only when the user explicitly requests both a synthesis "
                "and the complete raw evidence. When uncertain, use 'synthesized'."
            ),
            "default": "synthesized",
        },
    },
    requires_state=True,
    example={
        "action": "knowledge_search",
        "input": {
            "query": "What did we decide about the knowledge engine?",
            "sources": "chats,memory",
            "max_results": 10,
            "max_capabilities": 2,
            "response_mode": "synthesized",
        },
    },
)
def knowledge_search(
    state,
    query: str,
    sources: str | list[str] | None = None,
    max_results=10,
    max_capabilities=3,
    include_trace=False,
    allow_network=False,
    response_mode="synthesized",
    since_days: int | None = None,
    category: str | None = None,
) -> str:
    if since_days is not None and (type(since_days) is not int or since_days < 1):
        raise ValueError("since_days must be a positive integer.")
    mode = _parse_response_mode(response_mode)
    root = runtime_data_root(state).absolute()
    config = load_knowledge_config(data_root=root)
    request = KnowledgeSearchRequest(
        query=query,
        max_results=int(max_results),
        max_capabilities=int(max_capabilities),
        sources=_parse_sources(sources),
        include_trace=_parse_bool(include_trace, default=False),
        allow_network=_parse_bool(allow_network, default=False),
        cwd=str(root),
        since_days=since_days,
        category=normalize_category(category) if category is not None else None,
    )

    result = _knowledge_engine(root, config.qdrant).search(request)
    raw = result.to_dict()

    if mode == "raw":
        return json.dumps(
            {"response_mode": "raw", **raw},
            ensure_ascii=False,
            indent=2,
        )

    if not config.synthesis.enabled:
        return json.dumps(
            {
                "response_mode": "raw",
                "requested_response_mode": mode,
                "synthesis_disabled": True,
                **raw,
            },
            ensure_ascii=False,
            indent=2,
        )

    try:
        synthesized = KnowledgeSynthesizer(config.synthesis).synthesize(result, state)
    except Exception as exc:
        if not config.synthesis.fallback_to_raw:
            raise
        return json.dumps(
            {
                "response_mode": "raw",
                "requested_response_mode": mode,
                "synthesis_error": str(exc),
                **raw,
            },
            ensure_ascii=False,
            indent=2,
        )

    response = {
        "query": result.query,
        "response_mode": mode,
        **synthesized,
    }
    if mode == "both":
        response["raw"] = raw

    return json.dumps(response, ensure_ascii=False, indent=2)


def _parse_response_mode(value) -> str:
    mode = str(value or "synthesized").strip().lower()
    if mode not in {"synthesized", "raw", "both"}:
        raise ValueError(
            "response_mode must be one of: 'synthesized', 'raw', or 'both'."
        )
    return mode


def _parse_bool(value, default: bool = False) -> bool:
    if value is None:
        return default

    if isinstance(value, bool):
        return value

    if isinstance(value, (int, float)):
        return bool(value)

    text = str(value).strip().lower()

    if text in {"1", "true", "yes", "y", "on"}:
        return True

    if text in {"0", "false", "no", "n", "off"}:
        return False

    return default


def _parse_sources(sources: str | list[str] | None) -> list[str] | None:
    if sources is None or sources == "":
        return None

    if isinstance(sources, list):
        parsed = [str(source).strip().lower() for source in sources if str(source).strip()]
        return parsed or None

    parsed = [part.strip().lower() for part in str(sources).split(",") if part.strip()]
    return parsed or None
