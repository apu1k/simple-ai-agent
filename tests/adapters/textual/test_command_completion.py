"""Exercise command completion through the original app bindings."""

import asyncio
from pathlib import Path

from adapters.textual.app import AgentTextualApp, ClipboardInput
from tests.runtime_helpers import make_runtime


def test_tab_completes_and_cycles_reload_commands_without_moving_focus(tmp_path: Path) -> None:
    runtime, _ = make_runtime(tmp_path)
    app = AgentTextualApp(runtime=runtime)

    async def drive() -> None:
        async with app.run_test() as pilot:
            field = app.query_one("#input", ClipboardInput)
            field.value = "\\relo"
            field.cursor_position = len(field.value)
            field.focus()

            for expected in ("\\reload_", "\\reload_context", "\\reload_runtime", "\\reload_context"):
                await pilot.press("tab")
                assert app.focused is field
                assert field.value == expected
                assert field.cursor_position == len(expected)

            field.value = "\\reload_runtime --"
            field.cursor_position = len(field.value)
            await pilot.press("tab")
            assert field.value == "\\reload_runtime --"
            assert app.focused is field

    try:
        asyncio.run(drive())
    finally:
        runtime.close()
