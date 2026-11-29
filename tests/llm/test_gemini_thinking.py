"""Gemini thinking-level routing for Google AI Studio and Vertex Gemini."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from llm.gemini_thinking import gemini_thinking_level
from llm.gemini_vertex import GeminiVertexClient
from llm.openai_chat import OpenAIChatClient
from llm.providers import ProviderConfig
from runtime.state import GEMINI_THINKING_LEVELS, ModelSettings

GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hello"}]


def make_chat_client(base_url=GOOGLE_URL):
    client = OpenAIChatClient(ProviderConfig(
        key="test", label="Test", api_key="test-key", base_url=base_url,
        api_type="chat_completions", default_model="gemini-flash-latest",
        supports_model_listing=False,
    ))
    endpoint = Mock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="answer", tool_calls=[]))],
    ))
    client._client.close()
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=endpoint)))
    return client, endpoint


def make_vertex_client():
    client = object.__new__(GeminiVertexClient)  # Skip ADC/project setup.
    client.model = "gemini-flash-latest"
    client._settings = None
    endpoint = Mock(return_value=SimpleNamespace(text="answer"))
    client._client = SimpleNamespace(models=SimpleNamespace(generate_content=endpoint))
    return client, endpoint


def test_google_ai_studio_default_omits_and_levels_apply_live():
    client, endpoint = make_chat_client()
    settings = ModelSettings()
    client.configure_model_settings(settings)
    client.chat(MESSAGES)
    assert "reasoning_effort" not in endpoint.call_args.kwargs
    for level in GEMINI_THINKING_LEVELS:
        settings.gemini_thinking_level = level
        client.chat(MESSAGES)
        assert endpoint.call_args.kwargs["reasoning_effort"] == level


def test_openai_effort_is_not_sent_to_google():
    client, endpoint = make_chat_client()
    client.configure_model_settings(ModelSettings(openai_reasoning_effort="xhigh", openai_flex=True))
    client.chat(MESSAGES)
    assert "reasoning_effort" not in endpoint.call_args.kwargs
    assert "service_tier" not in endpoint.call_args.kwargs


@pytest.mark.parametrize("base_url", ["https://api.openai.com/v1", "http://localhost:1234/v1"])
def test_gemini_level_is_not_sent_to_other_endpoints(base_url):
    client, endpoint = make_chat_client(base_url)
    client.configure_model_settings(ModelSettings(gemini_thinking_level="high"))
    client.chat(MESSAGES)
    assert "reasoning_effort" not in endpoint.call_args.kwargs


def test_vertex_default_omits_and_levels_apply_live():
    client, endpoint = make_vertex_client()
    settings = ModelSettings()
    client.configure_model_settings(settings)
    client.chat(MESSAGES)
    assert endpoint.call_args.kwargs["config"] == {"system_instruction": "sys"}
    for level in GEMINI_THINKING_LEVELS:
        settings.gemini_thinking_level = level
        client.chat(MESSAGES)
        assert endpoint.call_args.kwargs["config"]["thinking_config"] == {"thinking_level": level.upper()}


def test_reduced_worker_settings_and_invalid_values():
    # Night Shift workers pass a reduced settings object without a Gemini level.
    assert gemini_thinking_level(SimpleNamespace(openai_flex=False)) is None
    assert gemini_thinking_level(None) is None
    with pytest.raises(ValueError):
        gemini_thinking_level(SimpleNamespace(gemini_thinking_level="max"))
