"""Keep the service's model factory seam available during checkpoint recovery."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from runtime import service
from tests.runtime_helpers import make_runtime


def test_checkpoint_recovery_uses_service_model_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "state.sqlite3"
    original, _ = make_runtime(tmp_path, persistence_path=database)
    try:
        config = replace(original.state.model_config, model="saved-model")
        original.state.model_config = config
        original._checkpoint()
    finally:
        original.close()

    provider = SimpleNamespace(api_type=config.api_type)
    monkeypatch.setattr(service.AgentRuntime, "providers", property(lambda self: {config.provider_key: provider}))
    restored_llm = SimpleNamespace(supports_native_tools=False)
    factory = Mock(return_value=(config, restored_llm))
    monkeypatch.setattr(service, "build_model_config_and_client", factory)

    restored, _ = make_runtime(tmp_path, persistence_path=database)
    try:
        factory.assert_called_once_with(provider, "saved-model")
        assert restored.state.model_config == config
        assert restored.llm is restored_llm
    finally:
        restored.close()
