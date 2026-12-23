"""Textual client for the UI-independent agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import cached_property
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.suggester import SuggestFromList
from textual.widgets import Footer, Input, Static, Tree

from adapters.textual import (
    chat_history,
    commands,
    model_picker,
    model_settings,
    pending_overlay,
    widgets,
)
from adapters.textual.safety_overlay import SafetyOverlay

# Keep the original widget imports available to callers of this module.
from adapters.textual.widgets import ClipboardInput as ClipboardInput  # noqa: PLC0414
from adapters.textual.widgets import SandboxWorkerDot as SandboxWorkerDot  # noqa: PLC0414
from runtime.events import EventHistoryExpired, RuntimeSnapshot
from runtime.reload import RuntimeReloadError, run_reload_check, trigger_runtime_reload
from runtime.sandbox_rail import (
    dismiss_sandbox_jobs,
    list_sandbox_workers,
    paused_label,
    worker_cost_label,
)
from runtime.state import ModelSettingValue

if TYPE_CHECKING:
    from runtime.remote import RemoteRuntimeClient
    from runtime.service import AgentRuntime


class AgentTextualApp(App):
    """Render runtime snapshots/events without owning agent execution."""

    ENABLE_COMMAND_PALETTE = False
    AUTO_FOCUS = "#input"

    CSS_PATH: ClassVar[list[str | PurePath]] = [
        "styles/base.tcss",
        "styles/theme-dark.tcss",
        "styles/theme-light.tcss",
    ]

    BINDINGS: ClassVar[list[BindingType]] = [
        ("f10", "quit", "Quit"),

        ("f8", "toggle_theme", "Theme"),
        ("ctrl+g", "cancel_overlay", "Back"),

        Binding("tab", "input_complete_command", show=False),
        Binding("ctrl+w", "input_delete_word_left", show=False),
        Binding("alt+backspace", "input_delete_word_left", show=False),
        Binding("alt+delete", "input_delete_word_right", show=False),

        ("f9", "open_pending", "Pending"),
        ("f6", "open_safety", "Safety"),
        ("f2", "open_models", "Models"),
        ("f3", "open_chats", "Chats"),
        ("f4", "open_model_settings", "Settings"),
    ]

    INPUT_COMMANDS: ClassVar[list[str]] = commands.INPUT_COMMANDS

    def __init__(
        self, *, runtime: AgentRuntime | RemoteRuntimeClient | None = None, state: Any = None, llm: Any = None,
    ):
        super().__init__()
        if runtime is None:
            if state is None or llm is None:
                raise ValueError("Provide a runtime or both state and llm")
            from runtime.service import AgentRuntime
            runtime = AgentRuntime(state=state, llm=llm)
        elif state is not None or llm is not None:
            raise ValueError("Do not combine runtime with state/llm")
        self.runtime = runtime
        self._runtime_client_id: str | None = None
        self._runtime_cursor = 0
        self._theme_dark = True
        self._processing = False
        self._reloading_runtime = False
        self._safety_command_lock = asyncio.Lock()
        self._mode: Literal[
            "chat",
            "model_select",
            "model_settings_select",
            "pending_select",
            "safety_select",
            "chat_select",
        ] = "chat"

        self._messages: list[tuple[str, str]] = []
        self._sandbox_workers: list[dict[str, Any]] = []
        self._known_sandbox_states: dict[str, str] = {}
        self._sandbox_refresh_running = False
        self._sandbox_refresh_requested = False
        self._privileged_evidence_progress = ''
        self._models_by_provider: dict[str, list[str]] = {}
        self._model_provider_status: dict[str, str] = {}
        self._model_tree_loaded = False
        self._model_tree_loading = False
        self._model_search = ""
        self._visible_model_matches: list[tuple[str, str]] = []

        self._model_settings_search = ""
        self._visible_model_setting_matches: list[tuple[str, ModelSettingValue]] = []

        self._pending_search = ""
        self._visible_pending_ids: list[int | str] = []
        self._selected_pending_id: int | str | None = None
        self._reviewed_pending_edit: Any = None

        self._chat_search = ""
        self._visible_chat_sessions: list[Any] = []
        self._selected_chat_session_id: str | None = None

        self._command_completion_prefix = ""
        self._command_completion_matches: list[str] = []
        self._command_completion_index = -1

    @property
    def state(self):
        # Remote adapters expose only a credential-free display projection.
        return self.runtime.state

    @cached_property
    def safety_client(self):
        if hasattr(self.runtime, "safety_status"):
            return self.runtime
        # In-process mode before the runtime has its own safety implementation.
        from runtime.server import StandaloneSafety
        return StandaloneSafety()

    def compose(self) -> ComposeResult:
        with Container(id="top_status"):
            yield Static("", id="status_cwd")
            yield Static("", id="status_model")
            yield Static("", id="status_edits")
            yield widgets.ContextStatus()
        yield Static('', id='privileged_progress', classes='hidden')
        with Horizontal(id="chat_row"):
            with VerticalScroll(id="chat_scroll"):
                yield Static("", id="chat")
            yield VerticalScroll(id="sandbox_rail", classes="hidden")
        with Container(id="model_select", classes="hidden"):
            yield Static("Model selection is loading...", id="model_header")
            yield Tree("Models", id="model_tree")
        with Container(id="model_settings_select", classes="hidden"):
            yield Static("Runtime settings", id="model_settings_header")
            yield Tree("Settings", id="model_settings_tree")
        with Container(id="pending_select", classes="hidden"):
            yield Static("Pending requests", id="pending_header")
            with Container(id="pending_body"):
                with Container(id="pending_list_pane"):
                    yield Static("", id="pending_list")
                with VerticalScroll(id="pending_diff_scroll"):
                    yield Static("", id="pending_diff")
        yield SafetyOverlay()
        with Container(id="chat_select", classes="hidden"):
            yield Static("Chat sessions", id="chat_header")
            with Container(id="chat_body"):
                with VerticalScroll(id="chat_list_scroll"), Container(id="chat_list_pane"):
                    yield Static("", id="chat_list")
                with VerticalScroll(id="chat_detail_scroll"):
                    yield Static("", id="chat_detail")
                with VerticalScroll(id="chat_history_scroll"):
                    yield Static("", id="chat_history")
        yield ClipboardInput(
            placeholder="Type a message and press Enter...",
            suggester=SuggestFromList(self.INPUT_COMMANDS, case_sensitive=True),
            id="input",
        )
        yield Footer(compact=True, show_command_palette=False)

    def on_mount(self) -> None:
        self.screen.add_class("theme-dark")
        self._connect_runtime()
        self.set_interval(3, self._refresh_sandbox_rail)
        self._schedule_initial_input_focus()

    def _connect_runtime(self) -> None:
        self._runtime_client_id = self.runtime.attach_client(
            can_approve=getattr(self.runtime, "supports_privileged_approval", True),
        )
        try:
            self.runtime.initialize()
        except Exception:
            self.runtime.detach_client(self._runtime_client_id)
            self._runtime_client_id = None
            raise
        self._apply_runtime_snapshot()
        self.set_interval(0.05, self._drain_runtime_events)

    def _apply_runtime_snapshot(self) -> None:
        snapshot = self.runtime.snapshot()
        self._refresh_context_pill(snapshot)
        self._runtime_cursor = snapshot.sequence
        self._messages = list(snapshot.messages)
        self._render_chat()
        self._finish_agent_step()
        self._set_processing(snapshot.processing)
        if snapshot.progress:
            self._show_privileged_evidence_progress(snapshot.progress)

    def _drain_runtime_events(self) -> None:
        # Textual tears widgets down before dispatching the app's Unmount.
        if not self.is_running or self._runtime_client_id is None:
            return
        try:
            status = self.query_one(widgets.ContextStatus)
        except NoMatches:
            return
        if not status.is_attached:
            return
        try:
            events = self.runtime.events_since(self._runtime_cursor)
        except EventHistoryExpired:
            self._apply_runtime_snapshot()
            if self._mode == "pending_select":
                self._render_pending_view()
            return
        for event in events:
            self._runtime_cursor = event.sequence
            if event.kind == "message":
                self._append_chat(event.role, event.text)
            elif event.kind == "conversation_changed":
                self._reviewed_pending_edit = None
                self._selected_pending_id = None
                self._messages = list(event.messages)
                self._render_chat()
                self._finish_agent_step()
                self._set_processing(self.runtime.snapshot().processing)
            elif event.kind == "run_started":
                self._set_processing(True)
            elif event.kind == "run_finished":
                self._finish_agent_step()
            elif event.kind == "progress":
                self._show_privileged_evidence_progress(event.text)
            elif event.kind in {"debug", "tool", "raw", "error"}:
                self._append_log(event.kind, event.text)
            elif event.kind == "models_changed":
                self._update_provider_models_incremental(event.text, self.runtime.provider_models(event.text))
            elif event.kind == "providers_changed" and self._mode == "model_select":
                self._start_model_loading_incremental()
                for key in self.runtime.providers:
                    self._update_provider_models_incremental(key, self.runtime.provider_models(key))
                self._finish_model_loading()
            elif event.kind == "history_changed" and self._mode == "chat_select":
                self._render_chat_select_view()
        if events:
            self._refresh_context_pill(self.runtime.snapshot())
            self._refresh_state()
            if self._mode == "pending_select":
                self._render_pending_view()
            elif self._mode == "model_settings_select" and any(
                event.kind in {"state_changed", "run_started", "run_finished", "conversation_changed"}
                for event in events
            ):
                self._render_model_settings_tree()

    def _refresh_context_pill(self, snapshot: RuntimeSnapshot) -> None:
        self.query_one(widgets.ContextStatus).show_telemetry(
            snapshot.context_telemetry, recent_rebase=snapshot.context_rebase_recent,
        )

    def _schedule_initial_input_focus(self) -> None:
        """
        Apply best-effort startup focus to the command input.

        AUTO_FOCUS is the canonical Textual-side startup focus declaration.
        The explicit retries below handle normal layout/startup timing in both
        terminal and Serve modes.

        In Textual Serve/browser mode, the browser may still withhold keyboard
        events from the app until the page receives user activation, such as Tab
        or a mouse click. Python-side widget focus cannot fully override that
        browser focus boundary, so this remains best-effort rather than a hard
        guarantee for browser startup.
        """
        self._focus_input()
        self.call_after_refresh(self._focus_input)
        for delay in (0.05, 0.20, 0.50, 1.00):
            self.set_timer(delay, self._focus_input)

    def _focus_input(self) -> None:
        if not self.is_running or self._mode == "safety_select":
            return
        try:
            input_widget = self.query_one("#input", Input)
        except NoMatches:
            return
        if not input_widget.is_attached:
            return
        input_widget.disabled = False
        input_widget.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self._mode == "safety_select":
            return

        if self._mode == "model_select":
            self._submit_model_selection()
            return

        if self._mode == "model_settings_select":
            self._submit_model_setting_selection()
            return

        if self._mode == "pending_select":
            self._approve_selected_pending()
            return

        if self._mode == "chat_select":
            self._submit_chat_selection()
            return

        text = event.value.strip()
        input_widget = self.query_one("#input", Input)

        if not text:
            return

        allowed_while_running = {"\\pending", "\\settings"}
        if getattr(self.runtime, "supports_multi_chat", False):
            allowed_while_running.update({"\\chats", "\\new_chat", "\\history", "\\help", "\\state", "\\pwd", "\\theme", "\\quit"})
        # Safety and sandbox controls are available during a head run too.
        command = text.split(maxsplit=1)[0].lower()
        if (self._processing and text.lower() not in allowed_while_running
                and command not in {"\\reload_runtime", "\\safety", "\\autoapply", "\\steer", "\\resume"}):
            return

        input_widget.value = ""
        self._reset_command_completion()

        if text.startswith("\\"):
            self._handle_command(text)
            return

        self._start_agent_step(text)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "input":
            return

        if self._mode == "model_select":
            self._model_search = event.value.strip()
            self._render_model_tree()
            return

        if self._mode == "model_settings_select":
            self._model_settings_search = event.value.strip()
            self._render_model_settings_tree()
            return

        if self._mode == "pending_select":
            self._pending_search = event.value.strip()
            self._render_pending_view()
            return

        if self._mode == "chat_select":
            self._chat_search = event.value.strip()
            self._render_chat_select_view()

    def on_key(self, event) -> None:
        if event.key in {"tab", "shift+tab"}:
            try:
                input_widget = self.query_one("#input", Input)
                if self.focused is input_widget:
                    event.stop()
                    event.prevent_default()
                    if self._mode == "chat" and event.key == "tab":
                        self.action_input_complete_command()
                    input_widget.focus()
                    return
            except Exception:  # noqa: BLE001, S110
                pass


        if self._mode == "chat_select":
            key = event.key
            if key == "up":
                event.stop()
                self._move_chat_selection(-1)
                return
            if key == "down":
                event.stop()
                self._move_chat_selection(1)
                return
            if key == "home":
                event.stop()
                self._select_chat_index(0)
                return
            if key == "end":
                event.stop()
                self._select_chat_index(len(self._visible_chat_sessions) - 1)
                return
            if key == "pageup":
                event.stop()
                try:
                    self.query_one("#chat_detail_scroll", VerticalScroll).scroll_relative(y=-10, animate=False)
                except Exception:  # noqa: BLE001, S110
                    pass
                return
            if key == "pagedown":
                event.stop()
                try:
                    self.query_one("#chat_detail_scroll", VerticalScroll).scroll_relative(y=10, animate=False)
                except Exception:  # noqa: BLE001, S110
                    pass
                return

        if self._mode != "pending_select":
            return

        key = event.key
        if key == "up":
            event.stop()
            self._move_pending_selection(-1)
            return
        if key == "down":
            event.stop()
            self._move_pending_selection(1)
            return
        if key == "home":
            event.stop()
            self._select_pending_index(0)
            return
        if key == "end":
            event.stop()
            self._select_pending_index(len(self._visible_pending_ids) - 1)
            return
        if key == "pageup":
            event.stop()
            self._scroll_pending_diff(-10)
            return
        if key == "pagedown":
            event.stop()
            self._scroll_pending_diff(10)
            return
        if key in {"delete", "backspace"}:
            event.stop()
            self._reject_selected_pending()
            return

    @work(thread=True, group="runtime-reload")
    def _reload_runtime_worker(self, check_only: bool) -> None:
        try:
            if check_only:
                message = run_reload_check(self.runtime) or "Runtime reload check passed."
            else:
                message = trigger_runtime_reload(self.runtime)
        except RuntimeReloadError as error:
            self._from_any_thread(self._finish_runtime_reload, "Error", str(error))
        else:
            self._from_any_thread(self._finish_runtime_reload, "System", message)

    def _finish_runtime_reload(self, who: str, message: str) -> None:
        self._reloading_runtime = False
        self._append_chat(who, message)

    def action_cancel_overlay(self) -> None:
        if self._mode == "safety_select":
            self._mode = "chat"
            self.query_one(SafetyOverlay).add_class("hidden")
            self.query_one("#chat_row", Horizontal).remove_class("hidden")
            self.query_one("#input", Input).remove_class("hidden")
            self._set_processing(self._processing)
            self._refresh_footer_bindings()
            return
        if self._mode == "model_select":
            self._exit_model_select_mode()
            return
        if self._mode == "model_settings_select":
            self._exit_model_settings_mode()
            return
        if self._mode == "pending_select":
            self._exit_pending_select_mode()
            return
        if self._mode == "chat_select":
            self._exit_chat_select_mode()
            return

    def _from_any_thread(self, callback: Callable[..., None], *args: Any) -> None:
        """Marshal worker results to the UI; ignore a disconnected UI."""
        if self._runtime_client_id is None:
            return
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:
            # Work may finish after the UI has unmounted. Never fall back to
            # touching widgets from the worker thread.
            return

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        data = getattr(event.node, "data", None)
        if self._mode == "model_settings_select":
            if data and data[0] == "model_setting":
                self._set_model_setting(data[1], data[2])
            else:
                try:
                    event.node.toggle()
                except Exception:  # noqa: BLE001, S110
                    pass
            return

        if self._mode != "model_select":
            return

        data = getattr(event.node, "data", None)
        if not data or data[0] != "model":
            try:
                event.node.toggle()
            except Exception:  # noqa: BLE001, S110
                pass
            return

        _, provider_key, model = data
        self._switch_model(provider_key, model)

    def action_toggle_theme(self) -> None:
        self._theme_dark = not self._theme_dark
        if self._theme_dark:
            self.screen.remove_class("theme-light")
            self.screen.add_class("theme-dark")
        else:
            self.screen.remove_class("theme-dark")
            self.screen.add_class("theme-light")

        # Markdown syntax themes and diff colors are selected in Python, so
        # changing CSS classes alone is not enough for already-rendered content.
        self._render_chat()
        if self._mode == "pending_select":
            self._render_pending_diff()
        elif self._mode == "chat_select":
            self._render_chat_detail()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {
            "toggle_theme",
            "open_pending",
            "open_safety",
            "open_models",
            "open_model_settings",
            "open_chats",
        }:
            return self._mode == "chat"

        if action == "cancel_overlay":
            return self._mode in {
                "model_select",
                "model_settings_select",
                "pending_select",
                "safety_select",
                "chat_select",
            }

        return True

    def _refresh_footer_bindings(self) -> None:
        try:
            self.refresh_bindings()
        except AttributeError:
            try:
                self.query_one(Footer).refresh()
            except Exception:  # noqa: BLE001, S110
                pass

    def action_open_safety(self) -> None:
        if self._mode != "chat":
            return
        self._mode = "safety_select"
        self.query_one("#chat_row", Horizontal).add_class("hidden")
        self.query_one("#input", Input).add_class("hidden")
        self.query_one(SafetyOverlay).open()
        self._refresh_footer_bindings()

    def action_open_pending(self) -> None:
        if self._mode != "chat":
            return
        self._enter_pending_select_mode()

    def action_open_models(self) -> None:
        if self._mode != "chat":
            return
        self._enter_model_select_mode()

    def action_open_model_settings(self) -> None:
        if self._mode != "chat":
            return
        self._enter_model_settings_mode()

    def action_open_chats(self) -> None:
        if self._mode != "chat":
            return
        self._enter_chat_select_mode()

    def on_unmount(self) -> None:
        if self._runtime_client_id is not None:
            self.runtime.detach_client(self._runtime_client_id)
            self._runtime_client_id = None

    def _start_agent_step(self, text: str) -> None:
        try:
            self.runtime.submit(text)
            self._drain_runtime_events()
        except (RuntimeError, ValueError, OSError) as error:
            self._append_chat("Error", str(error))

    def _finish_agent_step(self) -> None:
        self._privileged_evidence_progress = ''
        progress = self.query_one('#privileged_progress', Static)
        progress.update('')
        progress.add_class('hidden')
        self._set_processing(False)
        self._refresh_state()
        if self._mode == 'pending_select':
            self._render_pending_view()

    def _set_processing(self, processing: bool) -> None:
        self._processing = processing
        if self._mode == "safety_select":
            return
        input_widget = self.query_one("#input", Input)
        input_widget.disabled = False
        if self._mode == "model_select":
            input_widget.placeholder = "Search models... Enter selects one match, Ctrl+G cancels"
        elif self._mode == "model_settings_select":
            input_widget.placeholder = "Search settings... Enter selects one match, Ctrl+G cancels"
        elif self._mode == "pending_select":
            input_widget.placeholder = "Search pending requests... Enter approve, Delete/Backspace reject, Ctrl+G cancels"
        elif self._mode == "chat_select":
            input_widget.placeholder = "Search chats... Enter loads selected chat, Ctrl+G cancels"
        elif processing:
            input_widget.placeholder = (
                "AI is processing... F3 / \\chats switches chats; \\new_chat starts another."
                if getattr(self.runtime, "supports_multi_chat", False)
                else "AI is processing... you can type, then press Enter when done."
            )
        else:
            input_widget.placeholder = "Type a message and press Enter..."
        input_widget.focus()

    def _append_log(self, kind: str, text: str) -> None:
        print(f"[{kind}] {text}", flush=True)

    def _refresh_state(self) -> None:
        self._refresh_header()
        self._refresh_sandbox_rail()

    def _refresh_sandbox_rail(self) -> None:
        if not self.is_running:
            return
        self._sandbox_refresh_requested = True
        if not self._sandbox_refresh_running:
            self._sandbox_refresh_running = True
            self._update_sandbox_rail()

    @work(group="sandbox-rail")
    async def _update_sandbox_rail(self) -> None:
        try:
            while self.is_running and self._sandbox_refresh_requested:
                self._sandbox_refresh_requested = False
                try:
                    rail = self.query_one("#sandbox_rail", VerticalScroll)
                except NoMatches:
                    return
                if not rail.is_attached:
                    return
                remote_workers = getattr(self.runtime, "sandbox_workers", None)
                if remote_workers is not None:
                    workers = remote_workers()
                else:
                    store = self.state.edit_store
                    workers = await asyncio.to_thread(list_sandbox_workers, store)
                    # The DOM can be torn down while the queue read is in flight.
                    if not self.is_running or not rail.is_attached:
                        return
                    if store is not self.state.edit_store:
                        self._sandbox_refresh_requested = True
                        continue
                if workers == self._sandbox_workers:
                    continue
                rail.set_class(not workers, "hidden")
                existing = [child for child in rail.children if isinstance(child, SandboxWorkerDot)]
                by_key = {dot.worker["key"]: dot for dot in existing}
                desired_keys = [worker["key"] for worker in workers]
                desired_set = set(desired_keys)
                for dot in existing:
                    if dot.worker["key"] not in desired_set:
                        await dot.remove()
                        if not self.is_running or not rail.is_attached:
                            return
                surviving_order = [dot.worker["key"] for dot in existing if dot.worker["key"] in desired_set]
                desired_surviving_order = [key for key in desired_keys if key in by_key]
                if surviving_order != desired_surviving_order:
                    # Only remount when sort order actually changed.
                    await rail.remove_children()
                    if not self.is_running or not rail.is_attached:
                        return
                    if workers:
                        await rail.mount(*(SandboxWorkerDot(worker) for worker in workers))
                else:
                    # Update existing dots in place so tooltips stay open and never flicker.
                    next_dot: SandboxWorkerDot | None = None
                    for worker in reversed(workers):
                        dot = by_key.get(worker["key"])
                        if dot is not None:
                            dot.update_worker(worker)
                        else:
                            dot = SandboxWorkerDot(worker)
                            await rail.mount(dot, before=next_dot)
                            if not self.is_running or not rail.is_attached:
                                return
                        next_dot = dot
                if not self.is_running or not rail.is_attached:
                    return
                self._sandbox_workers = workers
                known = self._known_sandbox_states
                self._known_sandbox_states = {worker["key"]: worker["state"] for worker in workers}
                for worker in workers:
                    state = worker["state"]
                    if (known.get(worker["key"]) in ("queued", "running", "paused")
                            and known[worker["key"]] != state
                            and state in ("paused", "completed", "failed", "cancelled", "cleanup_hold")):
                        label = paused_label(worker.get("session_status")) if state == "paused" else state.replace("_", " ")
                        detail = " Ask to review or apply it." if state == "completed" else ""
                        self._append_chat(
                            "System",
                            f"Sandbox job {worker['job_id']} {label} "
                            f"({worker['steps']}/{worker['max_steps']} steps, {worker['model']}).{detail}",
                        )
        finally:
            self._sandbox_refresh_requested = False
            self._sandbox_refresh_running = False

    @on(SandboxWorkerDot.Selected)
    def _sandbox_dot_selected(self, event: SandboxWorkerDot.Selected) -> None:
        if self._mode != "chat":
            return
        worker = event.worker
        state = worker["state"]
        if state in ("proposed", "apply_pending"):
            self._selected_pending_id = worker["pending_id"]
            self._enter_pending_select_mode()
            return

        job_id = worker["job_id"]
        label = paused_label(worker.get("session_status")) if state == "paused" else state.replace("_", " ")
        details = [f"Sandbox job {job_id}", label, f"{worker['steps']}/{worker['max_steps']} steps",
                   f"{worker['tool_calls']} tool calls"]
        if epoch := worker.get("epoch"):
            details.append(f"epoch {epoch}")
        if cost := worker_cost_label(worker.get("estimated_cost_usd", 0.0), worker.get("max_cost_usd", 0.0), separator=" / "):
            details.append(cost)
        if state == "cleanup_hold":
            hint = "Cleanup must be reconciled before dismissal."
        elif state in ("queued", "running", "paused"):
            hint = f"Queue a note with \\steer {job_id} <message>."
            if state == "paused":
                hint += f" Resume with \\resume {job_id} {commands.RESUME_OPTIONS}."
        else:
            hint = f"Use \\sandbox_dismiss {job_id} to hide this finished worker."
        self._append_chat("System", " · ".join(details) + f". {hint}")

    @work(group="sandbox-control")
    async def _control_sandbox_worker(
        self, session_id: str | None, job_id: str, *, message: str | None = None,
        extra_steps: int = 0, extra_deadline_seconds: float = 0.0, max_cost_usd: float | None = None, extra_tool_calls: int = 0,
    ) -> None:
        if self.state.chat_session_id != session_id:
            return
        try:
            if message is not None:
                action, arguments = self.runtime.steer_sandbox_worker, {"message": message}
                notice = f"Queued steering note for {job_id}."
            else:
                action = self.runtime.resume_sandbox_worker
                arguments = {"extra_steps": extra_steps, "extra_deadline_seconds": extra_deadline_seconds,
                             "max_cost_usd": max_cost_usd, "extra_tool_calls": extra_tool_calls}
                notice = f"Resumed {job_id}; worker is queued."
            if getattr(self.runtime, "sandbox_workers", None) is not None:
                action(job_id, **arguments)  # Remote client enqueues; acknowledgement arrives as a notice.
                return
            await asyncio.to_thread(action, job_id, **arguments)
        except Exception as error:  # noqa: BLE001
            if self.state.chat_session_id == session_id:
                self._append_chat("Error", f"Sandbox: {error}")
        else:
            if self.state.chat_session_id == session_id:
                self._append_chat("System", notice)
            self._refresh_sandbox_rail()

    @work(group="sandbox-dismiss")
    async def _dismiss_sandbox_workers(self, job_ids: list[str] | None) -> None:
        if getattr(self.runtime, "sandbox_workers", None) is not None:
            try:
                self.runtime.dismiss_sandbox_workers(job_ids)
            except Exception as error:  # noqa: BLE001
                self._append_chat("Error", str(error))
            return
        dismissed = await asyncio.to_thread(dismiss_sandbox_jobs, job_ids, edit_store=self.state.edit_store)
        self._append_chat("System", f"Dismissed sandbox workers: {', '.join(dismissed)}." if dismissed else
                          "No eligible finished sandbox workers were dismissed.")
        self._refresh_sandbox_rail()

    def _state_text(self) -> str:
        session_text = self.state.chat_session_id or "no active chat"
        return (
            f"cwd: {self.state.cwd}\n"
            f"provider: {self.state.model_config.provider_label}\n"
            f"model: {self.state.model_config.model}\n"
            f"api_type: {self.state.model_config.api_type}\n"
            f"include_diff: {self.state.model_settings.include_diff}\n"
            f"openai_flex (OpenAI only): {self.state.model_settings.openai_flex}\n"
            f"openai_reasoning_effort (OpenAI only): "
            f"{self.state.model_settings.openai_reasoning_effort or 'default'}\n"
            f"anthropic_reasoning_effort (Anthropic only): "
            f"{self.state.model_settings.anthropic_reasoning_effort or 'default'}\n"
            f"gemini_thinking_level (Gemini only): "
            f"{getattr(self.state.model_settings, 'gemini_thinking_level', None) or 'default'}\n"
            f"elevated commands: "
            f"{getattr(getattr(self.state, 'privileged_turn', None), 'status', 'disabled')}\n"
            f"chat_session: {session_text}"
        )

    def _show_privileged_evidence_progress(self, message: str) -> None:
        # Display only: execution and progress state belong to the runtime.
        self._privileged_evidence_progress = message
        progress = self.query_one('#privileged_progress', Static)
        progress.update(Text(message))
        progress.remove_class('hidden')
        self._refresh_header()

    # Bind the view helpers on the app itself so actions, overrides, and
    # callers continue to use the same app instance and method names.
    _is_internal_tool_summary = staticmethod(widgets._is_internal_tool_summary)
    _append_chat = widgets._append_chat
    _render_chat = widgets._render_chat
    _message_renderable = widgets._message_renderable
    _format_ai_markdown = widgets._format_ai_markdown
    _refresh_header = widgets._refresh_header
    action_input_delete_word_left = widgets.action_input_delete_word_left
    action_input_delete_word_right = widgets.action_input_delete_word_right

    _handle_command = commands._handle_command
    _safety_command = commands._safety_command
    action_input_complete_command = commands.action_input_complete_command
    _apply_command_completion = commands._apply_command_completion
    _reset_command_completion = commands._reset_command_completion
    _longest_common_prefix = commands._longest_common_prefix

    _pending_entries = pending_overlay._pending_entries
    _enter_pending_select_mode = pending_overlay._enter_pending_select_mode
    _exit_pending_select_mode = pending_overlay._exit_pending_select_mode
    _set_pending_header = pending_overlay._set_pending_header
    _render_pending_view = pending_overlay._render_pending_view
    _render_pending_list = pending_overlay._render_pending_list
    _render_pending_diff = pending_overlay._render_pending_diff
    _selected_pending_edit = pending_overlay._selected_pending_edit
    _select_pending_index = pending_overlay._select_pending_index
    _move_pending_selection = pending_overlay._move_pending_selection
    _scroll_pending_diff = pending_overlay._scroll_pending_diff
    _approve_selected_pending = pending_overlay._approve_selected_pending
    _reject_selected_pending = pending_overlay._reject_selected_pending

    _set_chat_header = chat_history._set_chat_header
    _enter_chat_select_mode = chat_history._enter_chat_select_mode
    _exit_chat_select_mode = chat_history._exit_chat_select_mode
    _render_chat_select_view = chat_history._render_chat_select_view
    _render_chat_list = chat_history._render_chat_list
    _scroll_chat_list_to_selected = chat_history._scroll_chat_list_to_selected
    _selected_chat_summary = chat_history._selected_chat_summary
    _render_chat_detail = chat_history._render_chat_detail
    _scroll_chat_history_to_bottom = chat_history._scroll_chat_history_to_bottom
    _scroll_chat_history_to_bottom_once = chat_history._scroll_chat_history_to_bottom_once
    _select_chat_index = chat_history._select_chat_index
    _move_chat_selection = chat_history._move_chat_selection
    _submit_chat_selection = chat_history._submit_chat_selection

    _enter_model_select_mode = model_picker._enter_model_select_mode
    _exit_model_select_mode = model_picker._exit_model_select_mode
    action_cancel_model_select = model_picker.action_cancel_model_select
    _set_model_header = model_picker._set_model_header
    _show_model_loading_tree = model_picker._show_model_loading_tree
    _models_with_default = model_picker._models_with_default
    _start_model_loading_incremental = model_picker._start_model_loading_incremental
    _load_models_worker = model_picker._load_models_worker
    _update_provider_models_incremental = model_picker._update_provider_models_incremental
    _finish_model_loading = model_picker._finish_model_loading
    _render_model_tree = model_picker._render_model_tree
    _submit_model_selection = model_picker._submit_model_selection
    _rebuild_runtime_for_provider_model = model_picker._rebuild_runtime_for_provider_model
    _switch_model = model_picker._switch_model

    _enter_model_settings_mode = model_settings._enter_model_settings_mode
    _exit_model_settings_mode = model_settings._exit_model_settings_mode
    _render_model_settings_tree = model_settings._render_model_settings_tree
    _submit_model_setting_selection = model_settings._submit_model_setting_selection
    _set_model_setting = model_settings._set_model_setting
    _set_include_diff_setting = model_settings._set_include_diff_setting
