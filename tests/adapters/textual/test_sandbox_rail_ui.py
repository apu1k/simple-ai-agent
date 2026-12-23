"""Pilot coverage of the worker rail with no real sandbox execution."""

import asyncio
from itertools import count
from threading import Event
from types import SimpleNamespace

import pytest
from textual.color import Color
from textual.widgets import Input

from adapters.textual import app as app_module
from adapters.textual.app import AgentTextualApp, SandboxWorkerDot
from night_shifts.sandbox_queue import SandboxQueue
from night_shifts.sandbox_runner import default_queue_db_path
from tests.runtime.test_sandbox_rail import (
    enqueue,
    finish,
    propose_apply,
    propose_job,
    start_worker,
)
from tests.runtime_helpers import make_runtime


@pytest.fixture
def sandbox_ui(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(queue.path))
    runtime, _ = make_runtime(tmp_path)
    try:
        yield AgentTextualApp(runtime=runtime), queue
    finally:
        runtime.close()


async def wait_until(pilot, condition):
    for _ in range(100):
        await pilot.pause(0.01)
        if condition():
            return
    assert condition(), "rail did not reach the expected state"


def test_default_rail_reads_only_the_test_queue(tmp_path):
    db_path = default_queue_db_path()
    assert db_path == tmp_path.resolve() / "sandbox_queue.sqlite3"
    assert not db_path.exists()
    runtime, _ = make_runtime(tmp_path)
    app = AgentTextualApp(runtime=runtime)

    async def scenario():
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            assert not app.query(SandboxWorkerDot)
            assert not db_path.exists()  # Polling an absent queue is read-only.
            job_id = enqueue(SandboxQueue(db_path), "isolated")
            app._refresh_sandbox_rail()
            await wait_until(pilot, lambda: bool(app.query(SandboxWorkerDot)))
            assert [dot.worker["job_id"] for dot in app.query(SandboxWorkerDot)] == [job_id]

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()


@pytest.mark.parametrize("remove_during_read", [False, True])
def test_refresh_worker_exits_cleanly_when_rail_unmounts(sandbox_ui, monkeypatch, remove_during_read):
    app, queue = sandbox_ui
    started, release = Event(), Event()
    real_list = app_module.list_sandbox_workers

    def read_queue(store):
        started.set()
        assert release.wait(timeout=5), "test did not release the queue read"
        return real_list(store)

    async def scenario():
        async with app.run_test():
            await app.workers.wait_for_complete()
            rail = app.query_one("#sandbox_rail")
            enqueue(queue, "in-flight")
            monkeypatch.setattr(app_module, "list_sandbox_workers", read_queue)
            try:
                if remove_during_read:
                    app._refresh_sandbox_rail()
                    assert await asyncio.to_thread(started.wait, 5)
                await rail.remove()
                if not remove_during_read:
                    app._refresh_sandbox_rail()
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert started.is_set() == remove_during_read
            assert not app._sandbox_refresh_running
            assert not app._sandbox_workers

    asyncio.run(scenario())


def test_empty_rail_collapses_and_queued_dot_shows_status(sandbox_ui):
    app, queue = sandbox_ui

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            rail = app.query_one("#sandbox_rail")
            chat = app.query_one("#chat_scroll")
            assert rail.has_class("hidden") and not rail.display
            full_width = chat.size.width
            job_id = enqueue(queue, "queued")
            app._refresh_state()
            await wait_until(pilot, lambda: len(rail.children) == 1)
            assert rail.display
            assert chat.size.width == full_width - 3
            dot = rail.query_one(SandboxWorkerDot)
            assert dot.has_class("sandbox-queued")
            assert dot.styles.color == Color.parse("#65CEF5")
            assert dot.tooltip == f"{job_id} · queued (0/36) · fixture-model"
            app._refresh_state()
            await wait_until(pilot, lambda: not app._sandbox_refresh_running)
            assert rail.query_one(SandboxWorkerDot) is dot  # Unchanged data leaves the DOM alone.
            queue.claim_next_job("fixture")
            queue.renew_lease(job_id, "fixture", steps=2, tool_calls=5)
            app._refresh_state()
            await wait_until(pilot, lambda: dot.has_class("sandbox-running") and "(2/36)" in str(dot.tooltip))
            assert rail.query_one(SandboxWorkerDot) is dot  # In-place update preserves widget & tooltip.
            assert await pilot.click(".sandbox-running")
            role, message = app._messages[-1]
            assert role == "System" and f"{job_id} · running · 2/36 steps · 5 tool calls" in message
            assert f"Queue a note with \\steer {job_id} <message>." in message
            await pilot.press("f8")
            assert dot.styles.color == Color.parse("#8B5300")

    asyncio.run(scenario())


@pytest.mark.parametrize("with_existing_dot", [False, True])
def test_multi_vm_mount_order_and_heartbeat_widget_identity(sandbox_ui, monkeypatch, with_existing_dot):
    app, queue = sandbox_ui
    clock = count(1000)
    monkeypatch.setattr("night_shifts.sandbox_queue.time", SimpleNamespace(time=lambda: next(clock)))
    anchor = None
    if with_existing_dot:
        anchor = enqueue(queue, "finished")
        queue.claim_next_job("fixture")
        finish(queue, anchor)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            rail = app.query_one("#sandbox_rail")
            anchor_dot = None
            if anchor is not None:
                await wait_until(pilot, lambda: len(rail.children) == 1)
                anchor_dot = rail.query_one(SandboxWorkerDot)
            else:
                assert not rail.children

            # Both running jobs first appear in the same refresh.
            first = enqueue(queue, "first")
            second = enqueue(queue, "second")
            assert (start_worker(queue), start_worker(queue)) == (first, second)
            expected = [second, first] + ([anchor] if anchor is not None else [])
            app._refresh_state()
            await wait_until(pilot, lambda: len(rail.children) == len(expected))
            mounted = list(rail.children)
            assert [dot.worker["job_id"] for dot in mounted] == expected
            if anchor_dot is not None:
                assert mounted[-1] is anchor_dot

            for steps, job_id in enumerate((first, second, first, second), 1):
                queue.renew_lease(job_id, "fixture", steps=steps)
                app._refresh_state()
                await wait_until(pilot, lambda job_id=job_id, steps=steps: any(
                    dot.worker["job_id"] == job_id and f"({steps}/36)" in str(dot.tooltip)
                    for dot in rail.children
                ))
                assert [dot.worker["job_id"] for dot in rail.children] == expected
                assert all(before is after for before, after in zip(mounted, rail.children, strict=True))

    asyncio.run(scenario())


@pytest.mark.parametrize("state,decision", [("proposed", "rejected"), ("apply_pending", "rejected"),
                                            ("apply_pending", "applied")])
def test_pending_dot_opens_f9_and_disappears_after_review(sandbox_ui, state, decision):
    app, queue = sandbox_ui
    store = app.state.edit_store
    store.propose_create(queue.path.parent / "unrelated.txt", "unrelated proposal")
    if state == "proposed":
        edit = propose_job(store, queue.path)
    else:
        job_id = enqueue(queue, "completed")
        queue.claim_next_job("fixture")
        finish(queue, job_id)
        edit = propose_apply(store, queue.path, job_id)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(pilot, lambda: bool(app.query(f".sandbox-{state}")))
            assert await pilot.click(f".sandbox-{state}")
            assert app._mode == "pending_select"
            assert app.query_one("#pending_select").display
            assert not app.query_one("#chat_row").display
            assert app._selected_pending_id == edit.id
            if decision == "rejected":
                await pilot.press("delete")
            else:
                # Model the outcome of approval without applying any guest files.
                store.begin_sandbox_apply(edit.id)
                store.finish_sandbox_apply(edit.id, "applied")
                app._refresh_state()
            await wait_until(pilot, lambda: not app.query_one("#sandbox_rail").display)
            await pilot.press("ctrl+g")
            assert app.query_one("#chat_row").display
            assert not app.query_one("#sandbox_rail").display

    asyncio.run(scenario())


def test_dismiss_command_handles_specific_job_and_all_else(sandbox_ui):
    app, queue = sandbox_ui
    finished = enqueue(queue, "finished")
    queue.claim_next_job("fixture")
    finish(queue, finished)
    cancelled = enqueue(queue, "cancelled")
    queue.request_cancel(cancelled)

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(pilot, lambda: len(app.query(SandboxWorkerDot)) == 2)
            assert not any("Sandbox job" in text for _, text in app._messages)  # No initial notices.
            input_box = app.query_one("#input", Input)
            input_box.value = f"\\sandbox_dismiss {finished}"
            await pilot.press("enter")
            await wait_until(pilot, lambda: not app.query(".sandbox-completed"))
            assert len(app.query(SandboxWorkerDot)) == 1
            assert ("System", f"Dismissed sandbox workers: {finished}.") in app._messages
            input_box.value = "\\sandbox_dismiss"
            await pilot.press("enter")
            await wait_until(pilot, lambda: not app.query_one("#sandbox_rail").display)
            assert ("System", f"Dismissed sandbox workers: {cancelled}.") in app._messages

    asyncio.run(scenario())


def test_running_completion_posts_one_notice_via_periodic_refresh(sandbox_ui):
    app, queue = sandbox_ui
    job_id = enqueue(queue, "running")
    queue.claim_next_job("fixture")
    queue.renew_lease(job_id, "fixture", steps=18, tool_calls=7)
    expected = ("System", f"Sandbox job {job_id} completed (18/36 steps, fixture-model). Ask to review or apply it.")

    async def scenario():
        async with app.run_test(size=(100, 30)) as pilot:
            await wait_until(pilot, lambda: bool(app.query(".sandbox-running")))
            finish(queue, job_id)
            # No runtime event or manual refresh: the independent timer sees the new status.
            await pilot.pause(3.2)
            await wait_until(pilot, lambda: expected in app._messages)
            assert app.query_one(".sandbox-completed").styles.color == Color.parse("#71DF9C")
            app._refresh_state()
            await wait_until(pilot, lambda: not app._sandbox_refresh_running)
            assert app._messages.count(expected) == 1

    asyncio.run(scenario())
