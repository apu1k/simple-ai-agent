"""Opt-in Gemini thinking level for Google AI Studio and Vertex Gemini."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from runtime.state import GEMINI_THINKING_LEVELS

GOOGLE_AI_STUDIO_HOST = "generativelanguage.googleapis.com"


def gemini_thinking_level(settings: Any) -> str | None:
    """Return the selected level, or None to keep the model default.

    Uses getattr because worker policies pass reduced settings objects that
    never carry a Gemini level. Unsupported model/level combinations are left
    to the API to reject; the selection is never silently downgraded.
    """
    level = getattr(settings, "gemini_thinking_level", None) if settings is not None else None
    if level is None:
        return None
    if level not in GEMINI_THINKING_LEVELS:
        raise ValueError(f"Invalid Gemini thinking level: {level!r}")
    return level


def google_ai_studio_thinking_options(base_url: str, settings: Any) -> dict:
    """Chat Completions options for Google's OpenAI-compatible endpoint only.

    Google maps ``reasoning_effort`` to Gemini's thinking level (Gemini 3+) or
    to a thinking budget (Gemini 2.5). Other endpoints are left unchanged.
    """
    level = gemini_thinking_level(settings)
    if level is None or urlsplit(base_url).hostname != GOOGLE_AI_STUDIO_HOST:
        return {}
    return {"reasoning_effort": level}


def vertex_thinking_config(settings: Any) -> dict | None:
    """``thinking_config`` for google-genai generate_content, or None."""
    level = gemini_thinking_level(settings)
    if level is None:
        return None
    return {"thinking_level": level.upper()}
