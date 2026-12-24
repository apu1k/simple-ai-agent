"""Credential filtering without loading settings, providers, or .env."""

from collections.abc import Mapping

# Include the credential names used by the project and its example providers.
_CREDENTIAL_NAMES = frozenset({
    "AI_AGENT_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GOOGLE_API_KEY",
    "GOOGLE_AI_STUDIO_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "LOCAL_OPENAI_API_KEY",
    "MISTRAL_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
    "OPENAI_PERSONAL_API_KEY",
    "OPENROUTER_API_KEY",
    "QDRANT_API_KEY",
    "XAI_API_KEY",
})

_CREDENTIAL_SUFFIXES = (
    "_API_KEY", "_API_SECRET", "_API_TOKEN", "_ACCESS_TOKEN", "_AUTH_TOKEN",
    "_REFRESH_TOKEN", "_TOKEN", "_SECRET", "_SECRET_KEY", "_PRIVATE_KEY",
    "_PASSWORD", "_PASSWD", "_CREDENTIAL", "_CREDENTIALS",
)

# Deliberately avoid broad prefixes such as "sk-" that could match settings.
_CREDENTIAL_PREFIXES = (
    "sk-ant-", "sk-proj-", "sk-or-", "aiza",
    "ghp_", "github_pat_", "gho_", "ghu_", "ghs_", "ghr_",
)


def scrub_environment(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of env without likely credentials; leave the input intact."""
    cleaned = {}
    for name, value in env.items():
        normalized = name.upper()
        if normalized in _CREDENTIAL_NAMES or normalized.endswith(_CREDENTIAL_SUFFIXES):
            continue
        if value.lstrip().lower().startswith(_CREDENTIAL_PREFIXES):
            continue
        cleaned[name] = value
    return cleaned
