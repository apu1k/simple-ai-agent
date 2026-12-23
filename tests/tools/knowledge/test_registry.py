from unittest.mock import Mock

import pytest

from tools.knowledge import registry as registry_module
from tools.knowledge.config import QdrantConfig
from tools.knowledge.models import KnowledgeSearchRequest
from tools.knowledge.registry import CapabilityRegistry, load_capability_definitions


@pytest.fixture(autouse=True)
def offline_backends(monkeypatch):
    # Search falls back on backend errors, so assert the factories were never
    # called rather than relying on their exceptions reaching the test.
    factories = {}
    for name in ("create_qdrant_client", "create_embedding_model"):
        factories[name] = Mock(side_effect=AssertionError(name))
        monkeypatch.setattr(registry_module, name, factories[name])
    yield
    for factory in factories.values():
        factory.assert_not_called()


def test_load_capability_definitions_from_yaml(tmp_path):
    capabilities_dir = tmp_path / "capabilities"
    capabilities_dir.mkdir()
    (capabilities_dir / "search_example.yaml").write_text(
        "id: search.example\n"
        "name: Search Example\n"
        "capability_type: search\n"
        "description: Searches example data.\n"
        "handler: tests.example.SearchExampleCapability\n"
        "tags: [example, data]\n"
        "examples: [Find example data]\n"
        "required_permissions: [example.read]\n"
        "sensitivity: local\n"
        "allow_network: false\n"
        "expected_latency_ms: 123\n"
        "expected_confidence: 0.8\n",
        encoding="utf-8",
    )

    capabilities = load_capability_definitions(capabilities_dir)

    assert len(capabilities) == 1
    capability = capabilities[0]
    assert capability.id == "search.example"
    assert capability.name == "Search Example"
    assert capability.handler == "tests.example.SearchExampleCapability"
    assert capability.tags == ["example", "data"]
    assert capability.examples == ["Find example data"]
    assert capability.required_permissions == ["example.read"]
    assert capability.sensitivity == "local"
    assert capability.allow_network is False
    assert capability.expected_latency_ms == 123
    assert capability.expected_confidence == 0.8


def test_load_capability_definitions_falls_back_when_directory_missing(tmp_path):
    capabilities = load_capability_definitions(tmp_path / "missing")

    assert {capability.id for capability in capabilities} == {
        "search.recent_chats",
        "search.long_term_memory",
    }


def test_capability_registry_routes_by_source_filter(tmp_path):
    capabilities = load_capability_definitions(tmp_path / "missing")
    registry = CapabilityRegistry(capabilities=capabilities, qdrant_config=QdrantConfig())
    request = KnowledgeSearchRequest(
        query="Qdrant",
        sources=["chats"],
        max_capabilities=2,
    )

    candidates = registry.search(request, top_k=5)

    assert [candidate.capability.id for candidate in candidates] == [
        "search.recent_chats"
    ]
    assert candidates[0].score > 0
    assert "qdrant" in candidates[0].reason.lower()


def test_capability_registry_respects_allow_network_flag(tmp_path):
    capabilities_dir = tmp_path / "capabilities"
    capabilities_dir.mkdir()
    (capabilities_dir / "internet.yaml").write_text(
        "id: search.internet\n"
        "name: Search Internet\n"
        "capability_type: search\n"
        "description: Searches the internet for fresh information.\n"
        "handler: tests.example.SearchInternetCapability\n"
        "tags: [internet, web]\n"
        "examples: [Search the web]\n"
        "allow_network: true\n",
        encoding="utf-8",
    )
    capabilities = load_capability_definitions(capabilities_dir)
    registry = CapabilityRegistry(capabilities=capabilities, qdrant_config=QdrantConfig())

    blocked = registry.search(
        KnowledgeSearchRequest(query="search internet", allow_network=False),
        top_k=5,
    )
    allowed = registry.search(
        KnowledgeSearchRequest(query="search internet", allow_network=True),
        top_k=5,
    )

    assert blocked == []
    assert [candidate.capability.id for candidate in allowed] == ["search.internet"]
