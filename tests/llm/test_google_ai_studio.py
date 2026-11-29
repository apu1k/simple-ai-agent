"""Google AI Studio (Gemini API key) via the OpenAI-compatible endpoint."""

from types import SimpleNamespace

from llm import model_listing
from llm.base import NativeToolCall
from llm.openai_chat import OpenAIChatClient, _strip_tool_call_extra_content
from llm.providers import ProviderConfig, load_providers

_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_SIGNATURE = {"google": {"thought_signature": "sig-a"}}


def _provider(base_url: str = _BASE_URL) -> ProviderConfig:
    return ProviderConfig(
        key="google_ai_studio",
        label="Google Gemini (AI Studio / API key)",
        api_key="test-key-only",
        base_url=base_url,
        api_type="chat_completions",
        default_model="gemini-flash-latest",
        supports_model_listing=True,
    )


def _clear_google_env(monkeypatch) -> None:
    for name in ("GOOGLE_AI_STUDIO_API_KEY", "GOOGLE_AI_STUDIO_BASE_URL", "GOOGLE_AI_STUDIO_DEFAULT_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_environment_registers_google_ai_studio(monkeypatch, tmp_path):
    config = tmp_path / "providers.toml"
    config.write_text('[[providers]]\nkey="openai"\nlabel="Existing"\napi_type="responses"\n', encoding="utf-8")
    monkeypatch.setattr("llm.providers.PROVIDERS_FILE", config)
    _clear_google_env(monkeypatch)

    assert "google_ai_studio" not in load_providers()

    monkeypatch.setenv("GOOGLE_AI_STUDIO_API_KEY", "test-key-only")
    provider = load_providers()["google_ai_studio"]
    assert provider.api_type == "chat_completions"
    assert provider.base_url == _BASE_URL
    assert provider.default_model == "gemini-flash-latest"
    assert provider.api_key == "test-key-only"


def test_explicit_toml_entry_is_not_duplicated(monkeypatch, tmp_path):
    config = tmp_path / "providers.toml"
    config.write_text(
        '[[providers]]\nkey="gemini"\nlabel="Mine"\napi_type="chat_completions"\n'
        'api_key_env="GOOGLE_AI_STUDIO_API_KEY"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("llm.providers.PROVIDERS_FILE", config)
    _clear_google_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_AI_STUDIO_API_KEY", "test-key-only")
    providers = load_providers()
    assert providers["gemini"].api_key == "test-key-only"
    assert "google_ai_studio" not in providers


def test_thought_signature_is_captured_from_tool_calls():
    client = OpenAIChatClient(_provider())
    tool_call = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="pwd", arguments="{}"),
        model_extra={"extra_content": _SIGNATURE},
    )
    response = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=None, tool_calls=[tool_call]),
    )])
    result = client._parse_response(response)
    assert result.tool_calls == [NativeToolCall("call_1", "pwd", {}, extra_content=_SIGNATURE)]


def test_extra_content_is_stripped_for_non_google_endpoints():
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "pwd", "arguments": "{}"},
             "extra_content": _SIGNATURE},
        ]},
    ]
    cleaned = _strip_tool_call_extra_content(messages)
    assert "extra_content" not in cleaned[1]["tool_calls"][0]
    # The stored transcript keeps the signature for later Gemini requests.
    assert messages[1]["tool_calls"][0]["extra_content"] == _SIGNATURE


def test_model_listing_normalizes_google_catalogue(monkeypatch):
    ids = ["models/gemini-flash-latest", "models/gemini-2.5-pro", "models/text-embedding-004",
           "models/gemini-embedding-001", "models/imagen-4.0-generate-001", "models/gemma-3-27b-it"]
    fake = SimpleNamespace(
        base_url=_BASE_URL,
        models=SimpleNamespace(list=lambda: SimpleNamespace(data=[SimpleNamespace(id=i) for i in ids])),
    )
    monkeypatch.setattr(model_listing, "_create_openai_client", lambda provider, **kwargs: fake)
    assert model_listing.list_models(_provider()) == [
        "gemini-2.5-pro", "gemini-flash-latest", "gemma-3-27b-it",
    ]
