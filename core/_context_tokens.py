"""Shared, dependency-free estimates for context accounting and budget checks."""

import json
from typing import Any

from core.context_compaction import CHARS_PER_TOKEN, provider_messages
from llm.anthropic_transcript import NATIVE_KEY
from llm.responses_transcript import REPLAY_KEY


def value_tokens(value: Any) -> int:
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=str,
    )
    return (len(text.encode("utf-8", errors="surrogatepass")) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def message_tokens(message: dict) -> int:
    projected, = provider_messages([message])
    # Charge framing but not local replay-routing metadata. Count all wire
    # payload fields, including Gemini parts, tool arguments and signatures.
    fields = {key: value for key, value in projected.items()
              if key not in {"role", "content", NATIVE_KEY, REPLAY_KEY}}
    return (4 + value_tokens(projected.get("content") or "")
            + (value_tokens(fields) if fields else 0))
