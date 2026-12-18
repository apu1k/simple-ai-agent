"""Context pill formatting and isolated Textual header refreshes."""
import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest
from rich.text import Text

from adapters.textual.app import AgentTextualApp
from adapters.textual.widgets import ContextStatus, format_context_pill
from core.context_harness import ContextTelemetrySnapshot
from tests.runtime_helpers import make_runtime


@pytest.mark.parametrize(("telemetry", "recent", "expected"), [
    (ContextTelemetrySnapshot(), False, ""),
    (ContextTelemetrySnapshot(tokens=18_000), False, "ctx ~18k"),
    (ContextTelemetrySnapshot(tokens=18_000, tokens_source="measured"), False, "ctx 18k"),
    (ContextTelemetrySnapshot(tokens=18_000, tokens_source="measured", cache_hit_pct=82), False,
     "ctx 18k · 82% cached"),
    (ContextTelemetrySnapshot(tokens=18_000, tokens_source="measured", cache_hit_pct=0), False,
     "ctx 18k · 0% cached"),
    (ContextTelemetrySnapshot(tokens=18_000, last_rebase_saved_tokens=54_000), True, "ctx ~18k · rebased -54k"),
    (ContextTelemetrySnapshot(tokens=18_000, last_rebase_saved_tokens=54_000), False, "ctx ~18k"),
])
def test_format_context_pill(telemetry, recent, expected):
    assert format_context_pill(telemetry, recent_rebase=recent) == expected


def test_header_only_updates_for_changed_pill_text(tmp_path, monkeypatch):
    runtime, _ = make_runtime(tmp_path)
    runtime.state.context_telemetry = ContextTelemetrySnapshot(tokens=18_000)
    app = AgentTextualApp(runtime=runtime)

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            pill = app.query_one(ContextStatus)
            assert str(pill.render()) == "ctx ~18k"
            dark_bg = pill.styles.background
            await pilot.press("f8")
            assert pill.styles.background != dark_bg
            assert str(pill.render()) == "ctx ~18k"
            update = Mock(wraps=pill.update)
            render_chat = Mock()
            monkeypatch.setattr(pill, "update", update)
            monkeypatch.setattr(app, "_render_chat", render_chat)

            with runtime._condition:
                runtime.state.context_telemetry = replace(runtime.state.context_telemetry, reclaimable_tokens=200)
                runtime._publish("debug", "same label")
            app._drain_runtime_events()
            update.assert_not_called()

            with runtime._condition:
                runtime.state.context_telemetry = replace(
                    runtime.state.context_telemetry, last_rebase_saved_tokens=54_000,
                )
                runtime._context_rebase_recent = True
                runtime._publish("tool", "CONTEXT COMPACTION: fixture")
            app._drain_runtime_events()
            update.assert_called_once_with(Text("ctx ~18k · rebased -54k", no_wrap=True, overflow="ellipsis"))
            render_chat.assert_not_called()
            assert app._messages == []

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()
