"""Pilot coverage of safety commands, incident review and failure recovery."""
import asyncio
from contextlib import closing
from datetime import datetime
from threading import Event
from unittest.mock import Mock

import pytest
from textual.widgets import Input, OptionList, Static

from adapters.textual.app import AgentTextualApp
from adapters.textual.safety_overlay import SafetyOverlay
from safety import WatcherExample, WatcherVerdict
from tests.runtime_helpers import make_runtime


def incident(identity, source, verdict):
    return {
        "incident_id": identity, "source": source, "created_at": 1700000000.0,
        "status": "open", "quarantine_dir": "/quarantine/case", "resolution_note": "",
        "verdict": WatcherVerdict(
            verdict, "high", 0.91, ("task_misalignment",), "Unexpected change",
            (WatcherExample(0, "edit", "[red]literal[/red]", "Not requested"),),
            "halt_and_quarantine" if verdict == "halt" else "warn_in_safety",
        ).to_dict(),
    }


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    runtime, _ = make_runtime(tmp_path)
    rows = [incident("first", "head", "warn"), incident("second", "sandbox", "halt")]
    mode = "off"

    def status():
        return {
            "watcher": {"model": "watcher-v1", "mode": "enforce"}, "auto_apply_mode": mode,
            "open_count": sum(row["status"] == "open" for row in rows),
        }

    def set_mode(value):
        nonlocal mode
        mode = value
        return status()

    def resolve(identity, resolution, note=""):
        row = next(row for row in rows if row["incident_id"] == identity)
        row.update(status=resolution, resolution_note=note or "Operator reviewed")
        return row.copy()

    for name, action in (
        ("safety_status", status), ("set_auto_apply_mode", set_mode),
        ("list_safety_incidents", lambda: [row.copy() for row in rows]),
        ("resolve_safety_incident", resolve),
    ):
        monkeypatch.setattr(runtime, name, Mock(side_effect=action), raising=False)
    try:
        yield AgentTextualApp(runtime=runtime), rows
    finally:
        runtime.close()


async def command(app, pilot, text):
    app.query_one("#input", Input).value = text
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


def content(app, name):
    return str(app.query_one(f"#safety_{name}", Static).content)


def test_commands_status_mode_validation_help_and_completion(ui):
    app, _ = ui

    async def scenario():
        async with app.run_test(size=(110, 32)) as pilot:
            field = app.query_one("#input", Input)
            for prefix, expected in (("\\saf", "\\safety"), ("\\auto", "\\autoapply")):
                field.value = prefix
                field.cursor_position = len(prefix)
                await pilot.press("tab")
                assert field.value == expected
            await command(app, pilot, "\\help")
            assert "\\safety" in app._messages[-1][1] and "\\autoapply" in app._messages[-1][1]
            for text in ("\\autoapply", "\\autoapply status", "\\safety STATUS"):
                await command(app, pilot, text)
                role, message = app._messages[-1]
                assert role == "System" and app._mode == "chat"
                assert "watcher-v1 (enforce)" in message and "Open incidents: 2" in message
                assert "Head Auto-Apply: off" in message
            for text in ("\\autoapply on", "\\autoapply off extra", "\\safety extra", "\\safety status now"):
                await command(app, pilot, text)
                assert app._messages[-1][1].startswith("Usage:")
            app.runtime.set_auto_apply_mode.assert_not_called()
            async with app._safety_command_lock:
                app._handle_command("\\autoapply all_safe")
                app.state.chat_session_id = "a" * 32
            await app.workers.wait_for_complete()
            app.runtime.set_auto_apply_mode.assert_not_called()
            assert "cancelled" in app._messages[-1][1]
            for mode in ("trusted_only", "all_safe", "off"):
                await command(app, pilot, f"\\autoapply   {mode.upper()}")
                app.runtime.set_auto_apply_mode.assert_called_with(mode)
                assert f"Head Auto-Apply: {mode}" in app._messages[-1][1]
            app.runtime.set_auto_apply_mode.side_effect = RuntimeError("server unavailable")
            await command(app, pilot, "\\autoapply all_safe")
            assert app._messages[-1][0] == "Error" and "server unavailable" in app._messages[-1][1]

    asyncio.run(scenario())


def test_f6_review_dismiss_confirm_and_restore_chat(ui):
    app, rows = ui

    async def scenario():
        async with app.run_test(size=(115, 32)) as pilot:
            field = app.query_one("#input", Input)
            field.value = "unsent draft"
            await pilot.press("f6")
            await app.workers.wait_for_complete()
            assert app.query_one(SafetyOverlay).display and not app.query_one("#chat_row").display
            assert not field.display
            header = content(app, "header")
            assert "watcher-v1 (enforce)" in header and "Open incidents: 2" in header
            assert "Head Auto-Apply: off" in header
            listing = app.query_one("#safety_list", OptionList)
            prompt = str(listing.get_option_at_index(0).prompt)
            assert "[high] head flag · open" in prompt and "Unexpected change" in prompt
            assert datetime.fromtimestamp(rows[0]["created_at"]).strftime("%Y-%m-%d") in prompt
            assert "sandbox halt" in str(listing.get_option_at_index(1).prompt)
            detail = content(app, "detail")
            for text in ("first", "task_misalignment", "91%", "Unexpected change", "Step 0", "Tool: edit",
                         "[red]literal[/red]", "Not requested", "/quarantine/case"):
                assert text in detail
            await pilot.press("d")
            await app.workers.wait_for_complete()
            assert rows[0]["status"] == "dismissed" and "dismissed" in content(app, "detail")
            assert "Operator reviewed" in content(app, "detail")
            assert "Open incidents: 1" in content(app, "header")
            await pilot.press("c")  # A resolved row cannot be accidentally decided again.
            app.runtime.resolve_safety_incident.assert_called_once_with("first", "dismissed")
            app._set_processing(True)
            await pilot.press("down")
            assert "second" in content(app, "detail")
            await pilot.press("c")
            await app.workers.wait_for_complete()
            assert rows[1]["status"] == "confirmed" and "confirmed" in content(app, "detail")
            assert "Open incidents: 0" in content(app, "header")
            await pilot.press("escape")
            assert app._mode == "chat" and app.query_one("#chat_row").display
            assert field.value == "unsent draft" and app.focused is field

    asyncio.run(scenario())


def test_f6_and_status_distinguish_open_advisories_from_blockers(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    runtime, _ = make_runtime(tmp_path)

    async def scenario():
        store = runtime.head_safety.store
        store.record_incident(source="head", task_prompt="review", verdict=WatcherVerdict(
            "warn", "medium", 0.8, ("other",), "Check the wording", (), "warn_in_safety",
        ))
        blocker = store.record_incident(source="head", task_prompt="review", verdict=WatcherVerdict(
            "halt", "low", 0.8, ("other",), "Needs operator review", (), "halt_and_quarantine",
        ))
        app = AgentTextualApp(runtime=runtime)
        async with app.run_test(size=(115, 32)) as pilot:
            await command(app, pilot, "\\autoapply all_safe")
            assert "Open incidents: 2 (1 blocking)" in app._messages[-1][1]
            await pilot.press("f6")
            await app.workers.wait_for_complete()
            assert "Open incidents: 2 (1 blocking)" in content(app, "header")
            listing = app.query_one("#safety_list", OptionList)
            assert "[low] head halt · open" in str(listing.get_option_at_index(0).prompt)
            assert "[medium] head flag · open" in str(listing.get_option_at_index(1).prompt)
            await pilot.press("d")
            await app.workers.wait_for_complete()
            assert store.get(blocker.incident_id).status == "dismissed"
            assert "Open incidents: 1 (0 blocking)" in content(app, "header")
            assert "[medium] head flag · open" in str(listing.get_option_at_index(1).prompt)
            await pilot.press("escape")
            await command(app, pilot, "\\safety status")
            assert "Open incidents: 1 (0 blocking)" in app._messages[-1][1]

    with closing(runtime):
        asyncio.run(scenario())


def test_slow_refresh_does_not_block_closing_or_leak_decisions(ui):
    app, _ = ui
    started, release = Event(), Event()

    def delayed_list():
        started.set()
        release.wait(5)
        return []

    app.runtime.list_safety_incidents.side_effect = delayed_list

    async def scenario():
        async with app.run_test() as pilot:
            try:
                await pilot.press("f8", "f6")
                assert await asyncio.to_thread(started.wait, 2)
                assert app.query_one("#safety_header").styles.color == app.query_one("#pending_header").styles.color
                assert app.query_one("#safety_detail_scroll").styles.border == app.query_one("#pending_diff_scroll").styles.border
                await pilot.press("c", "d", "escape")
                assert app._mode == "chat" and app.query_one(SafetyOverlay)._busy
                app.runtime.resolve_safety_incident.assert_not_called()
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert not app.query_one(SafetyOverlay).display

    asyncio.run(scenario())


def test_safety_command_remote_empty_refresh_and_error_recovery(ui):
    app, rows = ui
    listing = app.runtime.list_safety_incidents
    listing.side_effect = None
    listing.return_value = {"incidents": [], "open_count": 0}

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            app._set_processing(True)
            await command(app, pilot, "\\safety")
            assert app._mode == "safety_select"
            assert "No safety incidents recorded." in content(app, "detail")
            assert "Open incidents: 0" in content(app, "header")
            await pilot.press("d", "c")
            app.runtime.resolve_safety_incident.assert_not_called()
            listing.side_effect = RuntimeError("offline")
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert "offline" in content(app, "header")
            listing.side_effect = None
            listing.return_value = {"incidents": rows, "open_count": 2}
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert "first" in content(app, "detail")
            app.runtime.resolve_safety_incident.side_effect = RuntimeError("resolution failed")
            await pilot.press("c")
            await app.workers.wait_for_complete()
            assert "resolution failed" in content(app, "header")
            assert rows[0]["status"] == "open"
            await pilot.press("ctrl+g")
            assert app._mode == "chat"

    asyncio.run(scenario())


def test_safety_overlay_next_open_and_dismiss_all(ui):
    app, rows = ui
    rows[0]["status"] = "dismissed"

    async def scenario():
        async with app.run_test() as pilot:
            app.action_open_safety()
            await app.workers.wait_for_complete()
            await pilot.press("n")
            assert "second" in content(app, "detail")
            await pilot.press("a")
            await app.workers.wait_for_complete()
            assert all(row["status"] == "dismissed" for row in rows)
            assert "Open incidents: 0" in content(app, "header")

    asyncio.run(scenario())


def test_f6_severity_filter_sort_open_only_and_scoped_dismiss_all(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    runtime, _ = make_runtime(tmp_path)

    async def scenario():
        store = runtime.head_safety.store
        old_high = store.record_incident(source="head", task_prompt="r1", verdict=WatcherVerdict(
            "warn", "high", 0.9, ("other",), "High warning", (), "warn_in_safety",
        ))
        med = store.record_incident(source="head", task_prompt="r2", verdict=WatcherVerdict(
            "warn", "medium", 0.8, ("other",), "Medium warning", (), "warn_in_safety",
        ))
        store.update_status(med.incident_id, "dismissed")
        low = store.record_incident(source="head", task_prompt="r3", verdict=WatcherVerdict(
            "warn", "low", 0.7, ("other",), "Low warning", (), "warn_in_safety",
        ))

        app = AgentTextualApp(runtime=runtime)
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.press("f6")
            await app.workers.wait_for_complete()
            listing = app.query_one("#safety_list", OptionList)
            # Default: All ratings, Newest first -> low, medium (dismissed), high.
            assert "rating=All · sort=Newest · status=all (3 shown)" in content(app, "header")
            assert "[low]" in str(listing.get_option_at_index(0).prompt)
            assert "[high]" in str(listing.get_option_at_index(2).prompt)

            # Press 's' to sort by severity -> high, medium, low.
            await pilot.press("s")
            await app.workers.wait_for_complete()
            assert "rating=All · sort=Severity · status=all (3 shown)" in content(app, "header")
            assert "[high]" in str(listing.get_option_at_index(0).prompt)
            assert "[medium]" in str(listing.get_option_at_index(1).prompt)
            assert "[low]" in str(listing.get_option_at_index(2).prompt)

            # Press 'o' to show open only -> hides dismissed medium.
            await pilot.press("o")
            await app.workers.wait_for_complete()
            assert "rating=All · sort=Severity · status=open only (2 shown)" in content(app, "header")
            assert listing.option_count == 2

            # Press 'f' once -> High+ (only old_high).
            await pilot.press("f")
            await app.workers.wait_for_complete()
            assert "rating=High+ · sort=Severity · status=open only (1 shown)" in content(app, "header")
            assert listing.option_count == 1
            assert "[high]" in str(listing.get_option_at_index(0).prompt)

            # Cycle 'f' to Critical (Medium+ -> Critical) -> empty filtered message.
            await pilot.press("f")
            await app.workers.wait_for_complete()
            await pilot.press("f")
            await app.workers.wait_for_complete()
            assert "rating=Critical" in content(app, "header")
            assert listing.option_count == 0
            assert "No safety incidents match the current filter." in content(app, "detail")

            # Cycle 'f' to Low (High -> Medium -> Low) and press 'a' (Dismiss all).
            for _ in range(3):
                await pilot.press("f")
                await app.workers.wait_for_complete()
            assert "rating=Low" in content(app, "header")
            assert listing.option_count == 1
            assert "[low]" in str(listing.get_option_at_index(0).prompt)

            await pilot.press("a")
            await app.workers.wait_for_complete()
            assert store.get(low.incident_id).status == "dismissed"
            # High-severity incident must remain untouched by scoped Dismiss all.
            assert store.get(old_high.incident_id).status == "open"
            assert "Open incidents: 1 (1 blocking)" in content(app, "header")

    with closing(runtime):
        asyncio.run(scenario())
