"""Textual client for the UI-independent agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any, Literal

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, VerticalScroll
from textual.events import Click, Paste
from textual.geometry import Region
from textual.message import Message
from textual.suggester import SuggestFromList
from textual.widgets import Footer, Input, Static, Tree

from adapters.textual.approval_review import render_privileged_review
from core.tool_artifacts import is_internal_tool_artifact
from runtime.chat_store import DEFAULT_CHAT_TURN_LIMIT
from runtime.events import EventHistoryExpired
from runtime.privileged_turn import ELEVATED_OPERATION, PendingPrivilege
from runtime.reload import RuntimeReloadError, run_reload_check, trigger_runtime_reload
from runtime.sandbox_rail import dismiss_sandbox_jobs, list_sandbox_workers
from runtime.state import (
    ANTHROPIC_REASONING_EFFORTS,
    GEMINI_THINKING_LEVELS,
    OPENAI_REASONING_EFFORTS,
    ModelSettingValue,
)

if TYPE_CHECKING:
    from runtime.remote import RemoteRuntimeClient
    from runtime.service import AgentRuntime


class ClipboardInput(Input):
    """Input with reliable paste — uses terminal's Paste event when available."""

    def on_paste(self, event: Paste) -> None:
        """Insert a remote terminal/browser paste as a single input line."""
        # Suppress Input's default handler, which keeps only the first line.
        event.prevent_default()
        event.stop()
        if event.text:
            # Preserve meaningful intra-line spacing while replacing line breaks.
            # Expand tabs because Textual 8.2.7 accounts for them differently in
            # cursor offsets and virtual content width, which can leave the final
            # columns outside the input's horizontal scroll range.
            text = " ".join(line.expandtabs(4) for line in event.text.splitlines())
            self.replace(text, *self.selection)
            # A first update from an empty value does not trigger Input's normal
            # cursor-scrolling watcher. Ensure a long paste follows the cursor.
            self.call_after_refresh(self._scroll_cursor_into_view)

    def _scroll_cursor_into_view(self) -> None:
        self.scroll_to_region(
            Region(self._cursor_offset, 0, width=1, height=1),
            force=True,
            animate=False,
        )



class SandboxWorkerDot(Static):
    class Selected(Message):
        def __init__(self, worker: dict[str, Any]) -> None:
            super().__init__()
            self.worker = worker

    def __init__(self, worker: dict[str, Any]) -> None:
        state = worker["state"]
        super().__init__("○" if state == "proposed" else "●", markup=False,
                         classes=f"sandbox-dot sandbox-{state}")
        self.worker = worker
        self.tooltip = worker["tooltip"]

    def on_click(self, event: Click) -> None:
        event.stop()
        self.post_message(self.Selected(self.worker))


class AgentTextualApp(App):
    """Render runtime snapshots/events without owning agent execution."""

    ENABLE_COMMAND_PALETTE = False
    AUTO_FOCUS = "#input"

    CSS_PATH = [
        "styles/base.tcss",
        "styles/theme-dark.tcss",
        "styles/theme-light.tcss",
    ]

    BINDINGS = [
        ("f10", "quit", "Quit"),

        ("f8", "toggle_theme", "Theme"),
        ("ctrl+g", "cancel_overlay", "Back"),

        Binding("tab", "input_complete_command", show=False),
        Binding("ctrl+w", "input_delete_word_left", show=False),
        Binding("alt+backspace", "input_delete_word_left", show=False),
        Binding("alt+delete", "input_delete_word_right", show=False),

        ("f9", "open_pending", "Pending"),
        ("f2", "open_models", "Models"),
        ("f3", "open_chats", "Chats"),
        ("f4", "open_model_settings", "Settings"),
    ]

    INPUT_COMMANDS = [
        "\\help",
        "\\models",
        "\\settings",
        "\\pending",
        "\\sandbox_dismiss",
        "\\chats",
        "\\new_chat",
        "\\history",
        "\\reload_context",
        "\\reload_runtime",
        "\\compact",
        "\\reset",
        "\\pwd",
        "\\cd",
        "\\state",
        "\\theme",
        "\\quit",
    ]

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
        self._mode: Literal[
            "chat",
            "model_select",
            "model_settings_select",
            "pending_select",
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

    def compose(self) -> ComposeResult:
        with Container(id="top_status"):
            yield Static("", id="status_cwd")
            yield Static("", id="status_model")
            yield Static("", id="status_edits")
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
        with Container(id="chat_select", classes="hidden"):
            yield Static("Chat sessions", id="chat_header")
            with Container(id="chat_body"):
                with VerticalScroll(id="chat_list_scroll"):
                    with Container(id="chat_list_pane"):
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
            self._refresh_state()
            if self._mode == "pending_select":
                self._render_pending_view()
            elif self._mode == "model_settings_select" and any(
                event.kind in {"state_changed", "run_started", "run_finished", "conversation_changed"}
                for event in events
            ):
                self._render_model_settings_tree()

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
        if not self.is_running:
            return
        input_widget = self.query_one("#input", Input)
        input_widget.disabled = False
        input_widget.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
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
        # Let reload report why it was refused rather than ignoring Enter.
        is_reload = text.split(maxsplit=1)[0].lower() == "\\reload_runtime"
        if self._processing and not is_reload and text.lower() not in allowed_while_running:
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
            except Exception:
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
                except Exception:
                    pass
                return
            if key == "pagedown":
                event.stop()
                try:
                    self.query_one("#chat_detail_scroll", VerticalScroll).scroll_relative(y=10, animate=False)
                except Exception:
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

    def _handle_command(self, text: str) -> None:
        command = text.strip().lower()

        if command == "\\help":
            self._append_chat(
                "System",
                "Supported Textual commands: \\help, \\models, \\settings, \\pending, \\chats, \\new_chat, "
                "\\history, \\reload_context, \\reload_runtime, \\compact, \\reset, \\pwd, \\cd, \\state, \\theme, \\quit\n"
                "\\reload_context: reload the last 32 saved turns without intermediate tool exchanges; "
                "start a fresh provider conversation on the next message.\n"
                "\\compact: elide large tool output older than the last 3 turns now; "
                "the chat and provider conversation are kept.\n"
                "\\reset: clear model context entirely (does not reload saved turns).\n"
                "\\reload_runtime: restart the local managed Windows backend and Textual Serve; "
                "refresh your browser after they come back up.\n"
                "\\reload_runtime --check: verify the stack without draining or restarting it.\n"
                "\\sandbox_dismiss [job_id]: on the sandbox host, hide one finished worker or all "
                "visible finished workers with no pending apply or cleanup hold.",
            )
            return

        parts = command.split()
        if parts[:1] == ["\\sandbox_dismiss"]:
            if len(parts) > 2:
                self._append_chat("System", "Usage: \\sandbox_dismiss [job_id]")
            elif getattr(self.runtime, "sandbox_workers", None) is not None:
                self._append_chat("System", "Run \\sandbox_dismiss in the local UI on the sandbox host.")
            else:
                self._dismiss_sandbox_workers(text.strip().split()[1:] or None)
            return

        if parts[:1] == ["\\reload_runtime"]:
            if parts[1:] not in ([], ["--check"]):
                self._append_chat("System", "Usage: \\reload_runtime [--check]")
            elif self._processing:
                self._append_chat("System", "Cannot reload the runtime while the agent is working. Finish the run first.")
            elif self._reloading_runtime:
                self._append_chat("System", "A runtime reload or reload check is already in progress.")
            else:
                check_only = len(parts) == 2
                self._reloading_runtime = True
                self._append_chat(
                    "System",
                    "Checking the managed Windows stack…" if check_only else
                    "Checking the managed Windows stack before reloading. If disconnected, refresh your browser in a few seconds.",
                )
                self._reload_runtime_worker(check_only)
            return

        if command == "\\models":
            self._enter_model_select_mode()
            return

        if command == "\\settings":
            self._enter_model_settings_mode()
            return

        if command == "\\pending":
            self._enter_pending_select_mode()
            return

        if command == "\\chats":
            self._enter_chat_select_mode()
            return

        if command == "\\new_chat":
            try:
                self.runtime.new_chat()
                self._drain_runtime_events()
            except (RuntimeError, ValueError) as error:
                self._append_chat("Error", str(error))
            return

        if command == "\\history":
            self._append_chat("System", self.runtime.format_session_list(limit=20))
            return

        if command == "\\reload_context":
            try:
                self.runtime.reload_context()
                self._drain_runtime_events()
            except (RuntimeError, ValueError) as error:
                self._append_chat("Error", str(error))
            return

        if command == "\\compact":
            try:
                self.runtime.compact_context()
                self._drain_runtime_events()
            except (RuntimeError, ValueError) as error:
                self._append_chat("Error", str(error))
            return

        if command == "\\reset":
            try:
                self.runtime.reset_context()
                self._drain_runtime_events()
            except (RuntimeError, ValueError) as error:
                self._append_chat("Error", str(error))
            return

        if command == "\\pwd":
            self._append_chat("System", str(self.state.cwd))
            return

        if command.startswith("\\cd"):
            path = text.strip()[3:].strip()
            if not path:
                self._append_chat("System", "Usage: \\cd <path>")
                return
            try:
                self.runtime.change_directory(path)
                self._drain_runtime_events()
            except (RuntimeError, ValueError) as error:
                self._append_chat("Error", str(error))
            return

        if command == "\\state":
            self._append_chat("System", self._state_text())
            return

        if command == "\\theme":
            self.action_toggle_theme()
            self._append_chat("System", "Theme changed.")
            return

        if command == "\\quit":
            self.exit()
            return

        self._append_chat(
            "System",
            "Unknown command. Type \\help to see available commands.",
        )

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

    def _enter_model_select_mode(self) -> None:
        if self._processing:
            self._append_chat("System", "Cannot switch models while AI is processing.")
            return

        self._mode = "model_select"
        self._refresh_footer_bindings()
        self._model_search = ""
        self.query_one("#chat_row", Horizontal).add_class("hidden")
        self.query_one("#model_select", Container).remove_class("hidden")
        self.screen.add_class("model-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Search models... Enter selects one match, Ctrl+G cancels"
        input_widget.focus()

        if self._models_by_provider:
            # Show the cached model list immediately for fast selection, then
            # start a background refresh below. This lets a provider that failed
            # previously recover on the next \models open without making the
            # user wait on an empty/loading tree.
            self._render_model_tree()
        else:
            self._set_model_header("Loading provider model lists...")
            self._show_model_loading_tree()

        if not self._model_tree_loading:
            self._model_tree_loading = True
            self._load_models_worker()

    def _exit_model_select_mode(self) -> None:
        self._mode = "chat"
        self._refresh_footer_bindings()
        self.query_one("#model_select", Container).add_class("hidden")
        self.query_one("#chat_row", Horizontal).remove_class("hidden")
        self.screen.remove_class("model-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Type a message and press Enter..."
        input_widget.focus()
        self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)

    def action_cancel_model_select(self) -> None:
        if self._mode == "model_select":
            self._exit_model_select_mode()

    def action_cancel_overlay(self) -> None:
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

    def _enter_model_settings_mode(self) -> None:
        # The overlay remains accessible while waiting; only revocation may
        # change a setting during an active turn (enforced on selection).
        self._mode = "model_settings_select"
        self._refresh_footer_bindings()
        self._model_settings_search = ""
        self.query_one("#chat_row", Horizontal).add_class("hidden")
        self.query_one("#model_settings_select", Container).remove_class("hidden")
        self.screen.add_class("model-settings-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Search settings... Enter selects one match, Ctrl+G cancels"
        input_widget.focus()
        self._render_model_settings_tree()

    def _exit_model_settings_mode(self) -> None:
        self._mode = "chat"
        self._refresh_footer_bindings()
        self.query_one("#model_settings_select", Container).add_class("hidden")
        self.query_one("#chat_row", Horizontal).remove_class("hidden")
        self.screen.remove_class("model-settings-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Type a message and press Enter..."
        input_widget.focus()
        self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)

    def _render_model_settings_tree(self) -> None:
        if self._mode != "model_settings_select":
            return

        options: list[tuple[str, ModelSettingValue, str, str]] = [
            ("elevated_commands", True, "Elevated commands: Enable next turn",
             "Each request needs acceptance in pending and Windows UAC. Arm expires in 2 minutes; "
             "turn budget 30 minutes. General command execution maximum 60 seconds. "
             "Ordinary shell calls remain unelevated; arbitrary approved scripts are not sandboxed."),
            ("elevated_commands", False, "Elevated commands: Disabled",
             "Revoke unused approvals and wake pending requests. Already launched actions are not undone."),
            ("include_diff", True, "Include diff: Enabled (True)",
             "Always include generated diffs in proposal results."),
            ("include_diff", "model", "Include diff: Model choice",
             "Include a diff only when the model requests it; each request defaults to disabled."),
            ("include_diff", False, "Include diff: Disabled (False)",
             "Never include generated diffs in proposal results."),
            ("openai_flex", True, "OpenAI Flex: Enabled (True)",
             "Lower cost, slower responses; requires a Flex-supported OpenAI model. "
             "15-minute timeout; no automatic standard-tier fallback."),
            ("openai_flex", False, "OpenAI Flex: Disabled (False)",
             "Use the project's default service tier and normal request timeout."),
            ("openai_reasoning_effort", None, "OpenAI reasoning effort: Default",
             "Omit the effort parameter and use the API default; not the same as none."),
        ]
        options.extend(
            ("openai_reasoning_effort", effort, f"OpenAI reasoning effort: {effort}",
             "Requires a model that supports this level; unsupported choices return an API error.")
            for effort in OPENAI_REASONING_EFFORTS
        )
        options.append(
            ("anthropic_reasoning_effort", None, "Anthropic reasoning effort: Default",
             "Leave effort and thinking at the Claude model's API defaults.")
        )
        options.extend(
            ("anthropic_reasoning_effort", effort, f"Anthropic reasoning effort: {effort}",
             "Claude Messages API only; available levels vary by model.")
            for effort in ANTHROPIC_REASONING_EFFORTS
        )
        options.append(
            ("gemini_thinking_level", None, "Gemini thinking level: Default",
             "Leave thinking at the Gemini model's API default.")
        )
        options.extend(
            ("gemini_thinking_level", level, f"Gemini thinking level: {level}",
             "Google AI Studio and Vertex Gemini only; available levels vary by model.")
            for level in GEMINI_THINKING_LEVELS
        )
        can_approve = getattr(self.runtime, "supports_privileged_approval", True)
        desktop_review = getattr(self.state, 'desktop_approval_enabled', False)
        can_arm = can_approve or desktop_review
        if desktop_review and not can_approve:
            options[0] = (
                'elevated_commands', True, 'Elevated commands: Enable next turn',
                'Each request opens a full review on the Windows host desktop and still requires UAC. '
                'Arm expires in 2 minutes. Ordinary shell calls remain unelevated.',
            )
        elif not can_arm:
            options = [option for option in options if option[0] != 'elevated_commands']
            options.insert(0, (
                'elevated_commands', True, 'Elevated commands: Enable next turn (unavailable)',
                'This backend has no Windows desktop reviewer. Restart with the standard Windows launcher '
                'or use terminal Textual in local mode.',
            ))
        query = self._model_settings_search.lower()
        visible = [
            option for option in options
            if not query or query in f"{option[0]} {option[2]} {option[3]}".lower()
        ]
        self._visible_model_setting_matches = [
            (key, value) for key, value, _, _ in visible if can_arm or key != 'elevated_commands'
        ]

        tree = self.query_one("#model_settings_tree", Tree)
        root = tree.root
        root.set_label("Runtime settings")
        root.remove_children()
        root.expand()

        for key, value, label, description in visible:
            if key == 'elevated_commands' and not can_arm:
                root.add_leaf(f"{label} — {description}")  # Informational; no selection action.
                continue
            if key == "elevated_commands":
                gate = getattr(self.state, "privileged_turn", None)
                current = gate is not None and gate.armed_operation == ELEVATED_OPERATION
            else:
                current = getattr(self.state.model_settings, key)
            if key == 'elevated_commands':
                gate = getattr(self.state, 'privileged_turn', None)
                current = current or (gate is not None and gate.status.startswith('active'))
            marker = "✓ " if value == current else ""
            node = root.add_leaf(f"{marker}{label} — {description}")
            node.data = ("model_setting", key, value)

        if visible and not self._visible_model_setting_matches:
            self.query_one("#model_settings_header", Static).update(
                "This setting requires a trusted local Windows approval session."
            )
        elif visible:
            self.query_one("#model_settings_header", Static).update(
                "Select an item, or narrow to one and press Enter. "
                "OpenAI Flex and effort apply to direct OpenAI requests. "
                "Anthropic effort applies to Claude Messages. Gemini thinking applies to "
                "Google AI Studio and Vertex Gemini. Supported levels vary by model."
            )
        else:
            root.add_leaf("No settings match your search.")
            self.query_one("#model_settings_header", Static).update(
                "No matching settings. Change the search text or press Ctrl+G to cancel."
            )

    def _submit_model_setting_selection(self) -> None:
        if not self._visible_model_setting_matches:
            return  # Keep the empty-search or local-only explanation visible.
        if len(self._visible_model_setting_matches) != 1:
            self.query_one("#model_settings_header", Static).update(
                f"{len(self._visible_model_setting_matches)} matches. Narrow the search to one or select a tree item."
            )
            return
        self._set_model_setting(*self._visible_model_setting_matches[0])

    def _set_model_setting(self, key: str, value: ModelSettingValue) -> None:
        if self._processing and not (key == "elevated_commands" and value is False):
            self._append_chat("System", "Cannot change model settings while AI is processing (except revoking elevation).")
            return
        try:
            self.runtime.set_model_setting(key, value, client_id=self._runtime_client_id)
        except (RuntimeError, ValueError, PermissionError) as error:
            self._append_chat("Error", str(error))
            return
        if not getattr(self.runtime, "supports_privileged_approval", True):
            self._exit_model_settings_mode()
            self._append_chat("System", "Setting change requested; server confirmation will update the display.")
            return
        if key == "elevated_commands" and isinstance(value, bool):
            gate = self.state.privileged_turn
            self._exit_model_settings_mode()
            self._append_chat(
                "System",
                f"Elevated commands: {gate.status}. Each request needs pending acceptance and UAC consent. "
                "General command limit: 60 seconds. Ordinary shell commands stay unelevated. "
                "Arbitrary approved scripts can change the device; timeouts do not undo effects.",
            )
        elif key == "include_diff" and (isinstance(value, bool) or value == "model"):
            self._set_include_diff_setting(value)
        elif key == "openai_flex" and isinstance(value, bool):
            self._exit_model_settings_mode()
            label = "enabled" if value else "disabled"
            self._append_chat(
                "System",
                f"OpenAI Flex processing {label}. Applies to subsequent direct OpenAI "
                "Responses/Chat Completions requests only; model support is required. "
                "Other providers are unchanged.",
            )
        elif key == "openai_reasoning_effort" and (value is None or value in OPENAI_REASONING_EFFORTS):
            self._exit_model_settings_mode()
            label = "API default" if value is None else value
            self._append_chat(
                "System",
                f"OpenAI reasoning effort set to {label}. Applies to subsequent direct OpenAI "
                "Responses/Chat Completions requests only. Supported levels vary by model; "
                "unsupported choices return an API error. Other providers are unchanged.",
            )
        elif key == "anthropic_reasoning_effort":
            self._exit_model_settings_mode()
            label = "API default" if value is None else str(value)
            self._append_chat("System", f"Anthropic reasoning effort set to {label}. Applies only to Claude Messages requests.")
        elif key == "gemini_thinking_level":
            self._exit_model_settings_mode()
            label = "API default" if value is None else str(value)
            self._append_chat(
                "System",
                f"Gemini thinking level set to {label}. Applies only to Google AI Studio and "
                "Vertex Gemini requests; unsupported levels return an API error.",
            )
        self._refresh_state()

    def _set_include_diff_setting(self, value: bool | Literal["model"]) -> None:
        label = "enabled" if value is True else "model choice" if value == "model" else "disabled"
        self._exit_model_settings_mode()
        self._append_chat("System", f"Proposal diff results set to {label}.")

    def _pending_entries(self) -> dict[int | str, Any]:
        return {identity: edit for identity, edit in self.runtime.pending().items()}

    def _enter_pending_select_mode(self) -> None:
        self._mode = "pending_select"
        self._refresh_footer_bindings()
        self._pending_search = ""
        self.query_one("#chat_row", Horizontal).add_class("hidden")
        self.query_one("#model_select", Container).add_class("hidden")
        self.query_one("#pending_select", Container).remove_class("hidden")
        self.screen.add_class("pending-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Search pending requests... Enter approve, Delete/Backspace reject, Ctrl+G cancels"
        input_widget.focus()
        self._render_pending_view()

    def _exit_pending_select_mode(self) -> None:
        self._mode = "chat"
        self._refresh_footer_bindings()
        self.query_one("#pending_select", Container).add_class("hidden")
        self.query_one("#chat_row", Horizontal).remove_class("hidden")
        self.screen.remove_class("pending-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Type a message and press Enter..."
        input_widget.focus()
        self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)

    def _set_pending_header(self, text: str) -> None:
        self.query_one("#pending_header", Static).update(text)

    def _render_pending_view(self) -> None:
        if self._mode != "pending_select":
            return

        pending = self._pending_entries()
        query = self._pending_search.lower()
        visible = []
        for edit_id, edit in sorted(pending.items(), key=lambda item: (isinstance(item[0], str), str(item[0]).zfill(32))):
            haystack = f"{edit.id} {getattr(edit, 'kind', 'elevated')} {edit.path}".lower()
            if not query or query in haystack:
                visible.append(edit_id)

        self._visible_pending_ids = visible

        if not visible:
            self._selected_pending_id = None
            self._reviewed_pending_edit = None
            self._set_pending_header("No pending requests match your search. Ctrl+G returns to chat.")
            self.query_one("#pending_list", Static).update(Text("No pending requests.", style="dim"))
            self.query_one("#pending_diff", Static).update(Text("", style="dim"))
            return

        if self._selected_pending_id not in visible:
            self._selected_pending_id = visible[0]

        self._set_pending_header(
            f"{len(visible)} pending request(s) — Up/Down select, Enter approve, Delete/Backspace reject, PageUp/PageDown scroll, Ctrl+G back."
        )
        self._render_pending_list()
        self._render_pending_diff()

    def _render_pending_list(self) -> None:
        text = Text()
        pending = self._pending_entries()
        for edit_id in self._visible_pending_ids:
            edit = pending.get(edit_id)
            if edit is None:
                continue
            marker = ">" if edit_id == self._selected_pending_id else " "
            path = str(edit.path)
            line = f"{marker} #{edit.id} [{getattr(edit, 'kind', 'ADMINISTRATOR')}] {path}\n"
            if edit_id == self._selected_pending_id:
                text.append(line, style="bold reverse")
            else:
                text.append(line)
        self.query_one("#pending_list", Static).update(text)

    def _render_pending_diff(self) -> None:
        edit = self._selected_pending_edit()
        # Approve exactly the immutable view rendered here, not a newer cached
        # proposal that arrived from the network just before the keypress.
        self._reviewed_pending_edit = edit
        if edit is None:
            self.query_one("#pending_diff", Static).update(Text("No pending edit selected.", style="dim"))
            return

        if isinstance(edit, PendingPrivilege):
            self.query_one('#pending_diff', Static).update(render_privileged_review(edit))
            self.query_one('#pending_diff_scroll', VerticalScroll).scroll_home(animate=False)
            return

        label = {'git_commit': 'Git request', 'sandbox_job': 'Sandbox job', 'sandbox_apply': 'Sandbox apply'}.get(edit.kind, 'Edit')
        metadata = Text(
            f"{label} #{edit.id} [{edit.kind}] {edit.status}\n{edit.path}\n\n",
            style="bold",
        )
        diff_text = edit.diff if edit.diff.strip() else "(no diff)"
        diff_render = Text(no_wrap=False, overflow="fold")

        if self._theme_dark:
            add_style = "#7BC47F"
            del_style = "#E08A8A"
            hunk_style = "#E3A35C"
            file_style = "#66B8FF"
            meta_style = "#B8AFA7"
        else:
            add_style = "#2E7D32"
            del_style = "#B23A48"
            hunk_style = "#8A5A32"
            file_style = "#1565A0"
            meta_style = "#666666"

        for line in diff_text.splitlines(keepends=True):
            if line.startswith("+++") or line.startswith("---"):
                diff_render.append(line, style=file_style)
            elif line.startswith("@@"):
                diff_render.append(line, style=hunk_style)
            elif line.startswith("+"):
                diff_render.append(line, style=add_style)
            elif line.startswith("-"):
                diff_render.append(line, style=del_style)
            elif line.startswith("diff ") or line.startswith("index "):
                diff_render.append(line, style=meta_style)
            else:
                diff_render.append(line)

        renderable = Group(metadata, diff_render)
        self.query_one("#pending_diff", Static).update(renderable)
        self.query_one("#pending_diff_scroll", VerticalScroll).scroll_home(animate=False)

    def _selected_pending_edit(self):
        if self._selected_pending_id is None:
            return None
        return self._pending_entries().get(self._selected_pending_id)

    def _select_pending_index(self, index: int) -> None:
        if not self._visible_pending_ids:
            return
        index = max(0, min(index, len(self._visible_pending_ids) - 1))
        self._selected_pending_id = self._visible_pending_ids[index]
        self._render_pending_list()
        self._render_pending_diff()

    def _move_pending_selection(self, delta: int) -> None:
        if not self._visible_pending_ids:
            return
        try:
            index = (
                self._visible_pending_ids.index(self._selected_pending_id)
                if self._selected_pending_id is not None else 0
            )
        except ValueError:
            index = 0
        self._select_pending_index(index + delta)

    def _scroll_pending_diff(self, amount: int) -> None:
        try:
            self.query_one("#pending_diff_scroll", VerticalScroll).scroll_relative(y=amount, animate=False)
        except Exception:
            pass

    def _approve_selected_pending(self) -> None:
        edit = self._reviewed_pending_edit
        if edit is None:
            self._set_pending_header("No pending edit selected.")
            return
        try:
            self.runtime.decide_pending(
                edit.id, accept=True, client_id=self._runtime_client_id,
                **({"revision": edit.revision} if hasattr(edit, "revision") else {}),
            )
            self._drain_runtime_events()
        except (KeyError, ValueError, RuntimeError, PermissionError, OSError) as e:
            self._append_chat("Error", str(e))
        self._render_pending_view()
        self._refresh_state()

    def _reject_selected_pending(self) -> None:
        edit = self._reviewed_pending_edit
        if edit is None:
            self._set_pending_header("No pending edit selected.")
            return
        try:
            self.runtime.decide_pending(
                edit.id, accept=False, client_id=self._runtime_client_id,
                **({"revision": edit.revision} if hasattr(edit, "revision") else {}),
            )
            self._drain_runtime_events()
        except (KeyError, ValueError, RuntimeError, PermissionError) as e:
            self._append_chat("Error", str(e))
        self._render_pending_view()
        self._refresh_state()

    def _set_chat_header(self, text: str) -> None:
        self.query_one("#chat_header", Static).update(text)

    def _enter_chat_select_mode(self) -> None:
        if self._processing and not getattr(self.runtime, "supports_multi_chat", False):
            self._append_chat("System", "Cannot switch chats while AI is processing.")
            return

        self._mode = "chat_select"
        self._refresh_footer_bindings()
        self._chat_search = ""
        self.query_one("#chat_row", Horizontal).add_class("hidden")
        self.query_one("#model_select", Container).add_class("hidden")
        self.query_one("#pending_select", Container).add_class("hidden")
        self.query_one("#chat_select", Container).remove_class("hidden")
        self.screen.add_class("chat-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Search chats... Enter loads selected chat, Ctrl+G cancels"
        input_widget.focus()

        self._render_chat_select_view()

    def _exit_chat_select_mode(self) -> None:
        self._mode = "chat"
        self._refresh_footer_bindings()
        self.query_one("#chat_select", Container).add_class("hidden")
        self.query_one("#chat_row", Horizontal).remove_class("hidden")
        self.screen.remove_class("chat-select-mode")

        input_widget = self.query_one("#input", Input)
        input_widget.value = ""
        input_widget.placeholder = "Type a message and press Enter..."
        input_widget.focus()
        self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)

    def _render_chat_select_view(self) -> None:
        if self._mode != "chat_select":
            return

        sessions = self.runtime.list_sessions(limit=200)
        query = self._chat_search.lower()
        visible = []
        for session in sessions:
            haystack = (
                f"{session.session_id} {session.title} {session.updated_at} "
                f"{session.provider_label} {session.model}"
            ).lower()
            if not query or query in haystack:
                visible.append(session)

        self._visible_chat_sessions = visible

        if not visible:
            self._selected_chat_session_id = None
            self._set_chat_header("No chat sessions match your search. Ctrl+G returns to chat.")
            self.query_one("#chat_list", Static).update(Text("No chat sessions.", style="dim"))
            self.query_one("#chat_detail", Static).update(Text("", style="dim"))
            self.query_one("#chat_history", Static).update(Text("", style="dim"))
            return

        visible_ids = {s.session_id for s in visible}
        if self._selected_chat_session_id not in visible_ids:
            self._selected_chat_session_id = visible[0].session_id

        self._set_chat_header(
            f"{len(visible)} chat session(s) — Up/Down select, Enter load, PageUp/PageDown scroll panes, Ctrl+G back."
        )
        self._render_chat_list()
        self._render_chat_detail()

    def _render_chat_list(self) -> None:
        text = Text(no_wrap=True, overflow="ellipsis")
        selected_index = 0
        for index, session in enumerate(self._visible_chat_sessions):
            selected = session.session_id == self._selected_chat_session_id
            if selected:
                selected_index = index
            marker = ">" if selected else " "

            # Keep each chat entry to exactly one visual row. The detail pane
            # contains the full timestamp/provider/model/title; the list must
            # stay compact so scroll math can map one session to one row.
            title = str(session.title or "").strip()
            title_text = f" {title[:10]}" if title else ""
            activity_reader = getattr(self.runtime, "session_activity", None)
            activity = activity_reader(session.session_id) if activity_reader else {}
            badges = []
            if activity.get("running"):
                badges.append("RUN")
            if activity.get("pending_count"):
                badges.append(f"{activity['pending_count']} pending")
            if activity.get("unread"):
                badges.append("NEW")
            badge_text = f" [{' | '.join(badges)}]" if badges else ""
            line = f"{marker} {session.session_id[:10]} {session.turn_count}t{title_text}{badge_text}\n"

            if selected:
                text.append(line, style="bold reverse")
            else:
                text.append(line)
        self.query_one("#chat_list", Static).update(text)
        self.call_after_refresh(self._scroll_chat_list_to_selected, selected_index)

    def _scroll_chat_list_to_selected(self, selected_index: int) -> None:
        if selected_index < 0:
            return
        try:
            scroll = self.query_one("#chat_list_scroll", VerticalScroll)
        except Exception:
            return

        # Keep the selected row roughly centered. This avoids fragile edge
        # detection against Textual scroll internals while keeping the selected
        # chat visible when navigating long lists.
        visible_rows = max(1, getattr(scroll.size, "height", 1) - 2)
        target_y = max(0, selected_index - (visible_rows // 2))
        scroll.scroll_to(y=target_y, animate=False)

    def _selected_chat_summary(self):
        if not self._selected_chat_session_id:
            return None
        for session in self._visible_chat_sessions:
            if session.session_id == self._selected_chat_session_id:
                return session
        return None

    def _render_chat_detail(self) -> None:
        session = self._selected_chat_summary()
        if session is None:
            self.query_one("#chat_detail", Static).update(Text("No chat selected.", style="dim"))
            return

        turns = self.runtime.load_original_turns(
            session.session_id, limit=DEFAULT_CHAT_TURN_LIMIT
        )

        detail = Text(
            f"Session details\n"
            f"id: {session.session_id}\n"
            f"created: {session.created_at}\n"
            f"updated: {session.updated_at}\n"
            f"provider/model: {session.provider_label} / {session.model}\n"
            f"turns: {session.turn_count}",
            style="bold",
        )
        self.query_one("#chat_detail", Static).update(detail)
        self.query_one("#chat_detail_scroll", VerticalScroll).scroll_home(animate=False)

        history_parts: list[Any] = [
            Text(f"History preview (last {DEFAULT_CHAT_TURN_LIMIT} turns)\n", style="bold")
        ]
        if not turns:
            history_parts.append(Text("No turns recorded yet.", style="dim"))
        else:
            first = True
            for turn in turns:
                user_text = str(turn.get("user", ""))
                assistant_text = str(turn.get("assistant_final", ""))

                if not first:
                    history_parts.append(Text(""))
                history_parts.append(self._message_renderable("You", user_text))
                history_parts.append(Text(""))
                history_parts.append(self._message_renderable("AI", assistant_text))
                first = False

        self.query_one("#chat_history", Static).update(Group(*history_parts))
        self._scroll_chat_history_to_bottom()

    def _scroll_chat_history_to_bottom(self) -> None:
        self._scroll_chat_history_to_bottom_once()
        self.call_after_refresh(self._scroll_chat_history_to_bottom_once)
        self.set_timer(0.05, self._scroll_chat_history_to_bottom_once)

    def _scroll_chat_history_to_bottom_once(self) -> None:
        try:
            self.query_one("#chat_history_scroll", VerticalScroll).scroll_end(animate=False)
        except Exception:
            pass

    def _select_chat_index(self, index: int) -> None:
        if not self._visible_chat_sessions:
            return
        index = max(0, min(index, len(self._visible_chat_sessions) - 1))
        self._selected_chat_session_id = self._visible_chat_sessions[index].session_id
        self._render_chat_list()
        self._render_chat_detail()

    def _move_chat_selection(self, delta: int) -> None:
        if not self._visible_chat_sessions:
            return
        ids = [s.session_id for s in self._visible_chat_sessions]
        try:
            index = ids.index(self._selected_chat_session_id)
        except ValueError:
            index = 0
        self._select_chat_index(index + delta)

    def _submit_chat_selection(self) -> None:
        session = self._selected_chat_summary()
        if session is None:
            self._set_chat_header("No chat selected.")
            return

        try:
            self.runtime.load_chat(session.session_id)
        except (RuntimeError, ValueError) as error:
            self._set_chat_header(str(error))
            return
        self._drain_runtime_events()
        self._exit_chat_select_mode()
        self._refresh_state()

    def _set_model_header(self, text: str) -> None:
        self.query_one("#model_header", Static).update(text)

    def _show_model_loading_tree(self) -> None:
        tree = self.query_one("#model_tree", Tree)
        root = tree.root
        root.set_label("Models")
        root.remove_children()
        root.add_leaf("Loading models...")
        root.expand()

    def _models_with_default(self, provider_key: str, models: list[str]) -> list[str]:
        provider = self.runtime.providers[provider_key]
        unique_models = list(dict.fromkeys(models))
        if provider.default_model:
            unique_models = [provider.default_model] + [
                model for model in unique_models if model != provider.default_model
            ]
        return unique_models

    def _start_model_loading_incremental(self) -> None:
        # Preserve any cached model lists so reopening \models is instant.
        # Provider API results fill in as each parallel refresh completes.
        had_cached_models = bool(self._models_by_provider)
        previous_models = self._models_by_provider
        self._models_by_provider = {
            key: self._models_with_default(key, previous_models.get(key, []))
            for key in self.runtime.providers
        }
        self._model_provider_status = {
            key: "skipped" if not provider.supports_model_listing else "loading"
            for key, provider in self.runtime.providers.items()
        }
        self._model_tree_loaded = had_cached_models
        self._model_tree_loading = True

        if self._mode == "model_select":
            self._render_model_tree()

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

    @work(thread=True, exclusive=True, group="model-listing")
    def _load_models_worker(self) -> None:
        self._from_any_thread(self._start_model_loading_incremental)

        fetchable = {
            key: provider
            for key, provider in self.runtime.providers.items()
            if provider.supports_model_listing
        }

        if not fetchable:
            self._from_any_thread(self._finish_model_loading)
            return

        def fetch_one(key: str) -> tuple[str, list[str]]:
            models = self.runtime.provider_models(key)
            return key, models

        max_workers = min(len(fetchable), 8)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_key = {
                executor.submit(fetch_one, key): key
                for key in fetchable
            }

            for future in as_completed(future_to_key):
                key = future_to_key[future]
                provider = self.runtime.providers[key]
                try:
                    finished_key, models = future.result()
                except Exception as e:
                    print(f"[model-listing] {provider.label}: {e}", flush=True)
                    finished_key = key
                    models = []

                self._from_any_thread(
                    self._update_provider_models_incremental,
                    finished_key,
                    models,
                )

        self._from_any_thread(self._finish_model_loading)

    def _update_provider_models_incremental(self, provider_key: str, models: list[str]) -> None:
        if provider_key not in self.runtime.providers:
            return

        if models:
            self._models_by_provider[provider_key] = self._models_with_default(provider_key, models)
        else:
            # list_provider_models currently returns [] for both errors and real
            # empty lists. Keep any cached successful list on refresh failure; on
            # first load this still leaves the configured default_model visible.
            self._models_by_provider[provider_key] = self._models_with_default(
                provider_key,
                self._models_by_provider.get(provider_key, []),
            )

        self._model_provider_status[provider_key] = "loaded"
        if self._mode == "model_select":
            self._render_model_tree()

    def _finish_model_loading(self) -> None:
        for key, status in list(self._model_provider_status.items()):
            if status == "loading":
                self._model_provider_status[key] = "unavailable"

        self._model_tree_loaded = True
        self._model_tree_loading = False
        if self._mode == "model_select":
            self._render_model_tree()

    def _render_model_tree(self) -> None:
        if self._mode != "model_select":
            return

        tree = self.query_one("#model_tree", Tree)
        root = tree.root
        root.set_label("Models")
        root.remove_children()
        root.expand()

        query = self._model_search.lower()
        current_provider = self.state.model_config.provider_key
        current_model = self.state.model_config.model
        visible_matches: list[tuple[str, str]] = []

        for key, provider in self.runtime.providers.items():
            models = self._models_by_provider.get(key, [])
            provider_matches = query in key.lower() or query in provider.label.lower()
            filtered_models = [
                model for model in models
                if not query or provider_matches or query in model.lower()
            ]

            if query and not filtered_models:
                continue

            status = self._model_provider_status.get(key, "loaded" if self._model_tree_loaded else "loading")
            status_suffix = ""
            if status == "loading":
                status_suffix = " — loading..."
            elif status == "unavailable":
                status_suffix = " — unavailable"
            elif status == "skipped":
                status_suffix = " — listing disabled"

            provider_node = root.add(f"{provider.label} [{key}]{status_suffix}")
            provider_node.expand()

            if not filtered_models:
                if status == "loading":
                    provider_node.add_leaf("Loading models...")
                elif status == "unavailable":
                    provider_node.add_leaf("Could not fetch models; enter model ID manually or configure default_model")
                else:
                    provider_node.add_leaf("No models available; configure default_model")
                continue

            for model in filtered_models:
                visible_matches.append((key, model))
                marker = "✓ " if key == current_provider and model == current_model else ""
                node = provider_node.add_leaf(f"{marker}{model}")
                node.data = ("model", key, model)

        self._visible_model_matches = visible_matches

        if not visible_matches:
            root.add_leaf("No models match your search.")
            self._set_model_header("No matching models. Change the search text or press Ctrl+G to cancel.")
        elif query:
            loading_count = sum(
                1 for status in self._model_provider_status.values()
                if status == "loading"
            )
            loading_suffix = f" {loading_count} provider(s) still loading." if loading_count else ""
            self._set_model_header(
                f"{len(visible_matches)} matching model(s). Narrow to one and press Enter, or select a tree item."
                f"{loading_suffix}"
            )
        else:
            loading_count = sum(
                1 for status in self._model_provider_status.values()
                if status == "loading"
            )
            if loading_count:
                self._set_model_header(
                    f"Model lists are loading in parallel; {loading_count} provider(s) still pending. "
                    "Type to search; Enter selects one match; Ctrl+G cancels."
                )
            else:
                self._set_model_header(
                    "Select a model from the tree. Type to search; Enter selects one match; Ctrl+G cancels."
                )

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        data = getattr(event.node, "data", None)
        if self._mode == "model_settings_select":
            if data and data[0] == "model_setting":
                self._set_model_setting(data[1], data[2])
            else:
                try:
                    event.node.toggle()
                except Exception:
                    pass
            return

        if self._mode != "model_select":
            return

        data = getattr(event.node, "data", None)
        if not data or data[0] != "model":
            try:
                event.node.toggle()
            except Exception:
                pass
            return

        _, provider_key, model = data
        self._switch_model(provider_key, model)

    def _submit_model_selection(self) -> None:
        if len(self._visible_model_matches) == 1:
            provider_key, model = self._visible_model_matches[0]
            self._switch_model(provider_key, model)
            return

        if not self._visible_model_matches:
            self._set_model_header("No matching models. Change the search text or press Ctrl+G to cancel.")
            return

        self._set_model_header(
            f"{len(self._visible_model_matches)} matches. Narrow search to one model or select a tree item."
        )

    def _rebuild_runtime_for_provider_model(self, provider, model: str) -> None:
        """Ask the runtime to switch; it owns the client and model context."""
        self.runtime.switch_model(provider.key, model)
        self._drain_runtime_events()
        self._refresh_state()

    def _switch_model(self, provider_key: str, model: str) -> None:
        provider = self.runtime.providers.get(provider_key)
        if provider is None:
            self._set_model_header(f"Unknown provider: {provider_key}")
            return

        try:
            self._rebuild_runtime_for_provider_model(provider, model)
        except Exception as e:
            self._set_model_header(f"Model switch failed: {e}")
            return

        self._exit_model_select_mode()
        if not getattr(self.runtime, "supports_privileged_approval", True):
            self._append_chat("System", "Model switch requested; awaiting server confirmation.")
        else:
            self._append_chat(
                "System",
                f"Model changed to {self.state.model_config.provider_label} / {self.state.model_config.model}.",
            )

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
                "chat_select",
            }

        return True

    def _refresh_footer_bindings(self) -> None:
        try:
            self.refresh_bindings()
        except AttributeError:
            try:
                self.query_one(Footer).refresh()
            except Exception:
                pass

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

    @staticmethod
    def _is_internal_tool_summary(text: str) -> bool:
        return is_internal_tool_artifact(text)

    def _append_chat(self, who: str, text: str) -> None:
        if who == "AI" and self._is_internal_tool_summary(text):
            return
        self._messages.append((who, text))
        self._render_chat()

    def _render_chat(self) -> None:
        renderables = []
        for index, (who, text) in enumerate(self._messages):
            if index > 0:
                renderables.append(Text(""))
            renderables.append(self._message_renderable(who, text))

        chat = self.query_one("#chat", Static)
        chat.update(Group(*renderables) if renderables else "")
        self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)

    def _message_renderable(self, who: str, text: str):
        if who == "You":
            return Text(text, style="dim")
        if who == "AI":
            return self._format_ai_markdown(text)
        if who == "Error":
            return Text(text, style="red")
        if who == 'Approval':
            return Text(text, style='bold #E3A35C' if self._theme_dark else 'bold #8A5A32')
        if who == "System":
            return Text(text, style="dim")
        return Text(text)

    def _format_ai_markdown(self, text: str):
        try:
            # Light theme -> no code background (avoids black boxes on white)
            # Dark theme -> use a dark syntax theme for proper highlighting
            code_theme = "" if not self._theme_dark else "dracula"
            return Markdown(text, code_theme=code_theme)
        except Exception:
            return Text(text)


    def _append_log(self, kind: str, text: str) -> None:
        print(f"[{kind}] {text}", flush=True)

    def _refresh_header(self) -> None:
        model_text = (
            f"{self.state.model_config.provider_label} / "
            f"{self.state.model_config.model}"
        )
        pending = self.runtime.pending()
        pending_count = sum(isinstance(identity, int) for identity in pending)
        elevated_count = len(pending) - pending_count
        connection = getattr(self.runtime, "connection_status", None)
        if connection:
            model_text += f" | {connection}"

        chat_id = self.state.chat_session_id
        chat_label = f"chat: {chat_id[:10]} | " if chat_id else ""
        self.query_one("#status_cwd", Static).update(chat_label + str(self.state.cwd))
        self.query_one("#status_model", Static).update(model_text)
        gate = getattr(self.state, "privileged_turn", None)
        privilege = gate.status if gate is not None else "disabled"
        self.query_one("#status_edits", Static).update(
            f"pending edits: {pending_count} | elevated requests: {elevated_count} | elevation: {privilege}"
        )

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
            while self._sandbox_refresh_requested:
                self._sandbox_refresh_requested = False
                remote_workers = getattr(self.runtime, "sandbox_workers", None)
                if remote_workers is not None:
                    workers = remote_workers()
                else:
                    store = self.state.edit_store
                    workers = await asyncio.to_thread(list_sandbox_workers, store)
                    if store is not self.state.edit_store:
                        self._sandbox_refresh_requested = True
                        continue
                if workers == self._sandbox_workers:
                    continue
                rail = self.query_one("#sandbox_rail", VerticalScroll)
                rail.set_class(not workers, "hidden")
                await rail.remove_children()
                if workers:
                    await rail.mount(*(SandboxWorkerDot(worker) for worker in workers))
                self._sandbox_workers = workers
                known = self._known_sandbox_states
                self._known_sandbox_states = {worker["key"]: worker["state"] for worker in workers}
                for worker in workers:
                    state = worker["state"]
                    if (known.get(worker["key"]) in ("queued", "running")
                            and state in ("completed", "failed", "cancelled", "cleanup_hold")):
                        detail = " Ask to review or apply it." if state == "completed" else ""
                        self._append_chat(
                            "System",
                            f"Sandbox job {worker['job_id']} {state.replace('_', ' ')} "
                            f"({worker['steps']}/{worker['max_steps']} steps, {worker['model']}).{detail}",
                        )
        finally:
            self._sandbox_refresh_running = False

    @on(SandboxWorkerDot.Selected)
    def _sandbox_dot_selected(self, event: SandboxWorkerDot.Selected) -> None:
        if self._mode != "chat":
            return
        worker = event.worker
        if worker["state"] in ("proposed", "apply_pending"):
            self._selected_pending_id = worker["pending_id"]
            self._enter_pending_select_mode()
        else:
            host = " on the sandbox host" if getattr(self.runtime, "sandbox_workers", None) is not None else ""
            hint = (
                "Cleanup must be reconciled before dismissal." if worker["state"] == "cleanup_hold" else
                f"Use \\sandbox_dismiss {worker['job_id']}{host} to hide finished workers."
            )
            self._append_chat(
                "System",
                f"Sandbox job {worker['job_id']} · {worker['state']} · "
                f"{worker['steps']}/{worker['max_steps']} steps · {worker['tool_calls']} tool calls. {hint}",
            )

    @work(group="sandbox-dismiss")
    async def _dismiss_sandbox_workers(self, job_ids: list[str] | None) -> None:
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

    def action_input_complete_command(self) -> None:
        input_widget = self.query_one("#input", Input)
        if self.focused is not input_widget:
            return

        if self._mode != "chat":
            return

        value = input_widget.value
        cursor = input_widget.cursor_position

        # Command completion is intentionally scoped to simple command input at
        # the end of the line. This avoids surprising edits inside normal chat
        # messages or partially typed arguments.
        if cursor != len(value) or not value.startswith("\\") or any(ch.isspace() for ch in value):
            self._reset_command_completion()
            return

        if (
            len(self._command_completion_matches) > 1
            and (value == self._command_completion_prefix or value in self._command_completion_matches)
        ):
            if value in self._command_completion_matches:
                current_index = self._command_completion_matches.index(value)
                next_index = (current_index + 1) % len(self._command_completion_matches)
            else:
                next_index = 0
            self._command_completion_index = next_index
            self._apply_command_completion(self._command_completion_matches[next_index])
            return

        matches = [command for command in self.INPUT_COMMANDS if command.startswith(value)]
        if not matches:
            self._reset_command_completion()
            return

        if len(matches) == 1:
            self._command_completion_prefix = matches[0]
            self._command_completion_matches = matches
            self._command_completion_index = 0
            self._apply_command_completion(matches[0])
            return

        common_prefix = self._longest_common_prefix(matches)
        self._command_completion_prefix = common_prefix
        self._command_completion_matches = matches
        self._command_completion_index = -1

        if len(common_prefix) > len(value):
            self._apply_command_completion(common_prefix)
            return

        self._command_completion_index = 0
        self._apply_command_completion(matches[0])

    def _apply_command_completion(self, text: str) -> None:
        input_widget = self.query_one("#input", Input)
        input_widget.value = text
        input_widget.cursor_position = len(text)
        input_widget.focus()

    def _reset_command_completion(self) -> None:
        self._command_completion_prefix = ""
        self._command_completion_matches = []
        self._command_completion_index = -1

    def _longest_common_prefix(self, values: list[str]) -> str:
        if not values:
            return ""

        prefix = values[0]
        for value in values[1:]:
            while not value.startswith(prefix):
                prefix = prefix[:-1]
                if not prefix:
                    return ""
        return prefix



    def action_input_delete_word_left(self) -> None:
        input_widget = self.query_one("#input", Input)
        if self.focused is not input_widget:
            return

        value = input_widget.value
        cursor = input_widget.cursor_position

        if cursor <= 0:
            return

        left = value[:cursor]
        right = value[cursor:]

        i = len(left)
        while i > 0 and left[i - 1].isspace():
            i -= 1
        while i > 0 and not left[i - 1].isspace():
            i -= 1

        input_widget.value = left[:i] + right
        input_widget.cursor_position = i

    def action_input_delete_word_right(self) -> None:
        input_widget = self.query_one("#input", Input)
        if self.focused is not input_widget:
            return

        value = input_widget.value
        cursor = input_widget.cursor_position

        if cursor >= len(value):
            return

        left = value[:cursor]
        right = value[cursor:]

        j = 0
        while j < len(right) and right[j].isspace():
            j += 1
        while j < len(right) and not right[j].isspace():
            j += 1

        input_widget.value = left + right[j:]
        input_widget.cursor_position = cursor

    def _show_privileged_evidence_progress(self, message: str) -> None:
        # Display only: execution and progress state belong to the runtime.
        self._privileged_evidence_progress = message
        progress = self.query_one('#privileged_progress', Static)
        progress.update(Text(message))
        progress.remove_class('hidden')
        self._refresh_header()
