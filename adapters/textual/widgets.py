"""Textual widgets and rendering for the main chat view."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual.containers import VerticalScroll
from textual.events import Click, Paste
from textual.geometry import Region
from textual.message import Message
from textual.widgets import Input, Static

from core.context_harness import ContextTelemetrySnapshot
from core.tool_artifacts import is_internal_tool_artifact

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


def _compact_tokens(tokens: int) -> str:
    if tokens < 1_000:
        return str(tokens)
    if tokens < 10_000:
        return f"{tokens / 1_000:.1f}".removesuffix(".0") + "k"
    return f"{tokens / 1_000:.0f}k"


def format_context_pill(telemetry: ContextTelemetrySnapshot, *, recent_rebase: bool = False) -> str:
    if not telemetry.tokens:
        return ""
    measured = telemetry.tokens_source == "measured"
    label = f"ctx {'' if measured else '~'}{_compact_tokens(telemetry.tokens)}"
    if measured and telemetry.cache_hit_pct is not None:
        label += f" · {telemetry.cache_hit_pct}% cached"
    if recent_rebase and telemetry.last_rebase_saved_tokens:
        label += f" · rebased -{_compact_tokens(telemetry.last_rebase_saved_tokens)}"
    return label


class ContextStatus(Static):
    """A single-line status widget, independent of the transcript and scroll."""

    def __init__(self) -> None:
        super().__init__("", id="status_context", markup=False)
        self._label = ""

    def show_telemetry(self, telemetry: ContextTelemetrySnapshot, *, recent_rebase: bool) -> None:
        label = format_context_pill(telemetry, recent_rebase=recent_rebase)
        if label != self._label:
            self._label = label
            self.update(Text(label, no_wrap=True, overflow="ellipsis"))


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

    @staticmethod
    def _glyph(state: str) -> str:
        return {"proposed": "○", "paused": "Ⅱ"}.get(state, "●")

    def __init__(self, worker: dict[str, Any]) -> None:
        state = worker["state"]
        super().__init__(self._glyph(state), markup=False,
                         classes=f"sandbox-dot sandbox-{state}")
        self.worker = worker
        self.tooltip = worker["tooltip"]

    def update_worker(self, worker: dict[str, Any]) -> None:
        old_state = self.worker.get("state")
        new_state = worker["state"]
        self.worker = worker
        if new_state != old_state:
            if old_state:
                self.remove_class(f"sandbox-{old_state}")
            self.add_class(f"sandbox-{new_state}")
            self.update(self._glyph(new_state))
        if self.tooltip != worker["tooltip"]:
            self.tooltip = worker["tooltip"]

    def on_click(self, event: Click) -> None:
        event.stop()
        self.post_message(self.Selected(self.worker))


def _is_internal_tool_summary(text: str) -> bool:
    return is_internal_tool_artifact(text)


def _append_chat(self: AgentTextualApp, who: str, text: str) -> None:
    if who == "AI" and self._is_internal_tool_summary(text):
        return
    self._messages.append((who, text))
    self._render_chat()


def _render_chat(self: AgentTextualApp) -> None:
    renderables = []
    for index, (who, text) in enumerate(self._messages):
        if index > 0:
            renderables.append(Text(""))
        renderables.append(self._message_renderable(who, text))

    chat = self.query_one("#chat", Static)
    chat.update(Group(*renderables) if renderables else "")
    self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)


def _message_renderable(self: AgentTextualApp, who: str, text: str):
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


def _format_ai_markdown(self: AgentTextualApp, text: str):
    try:
        # Light theme -> no code background (avoids black boxes on white)
        # Dark theme -> use a dark syntax theme for proper highlighting
        code_theme = "" if not self._theme_dark else "dracula"
        return Markdown(text, code_theme=code_theme)
    except Exception:  # noqa: BLE001
        return Text(text)


def _refresh_header(self: AgentTextualApp) -> None:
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


def action_input_delete_word_left(self: AgentTextualApp) -> None:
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


def action_input_delete_word_right(self: AgentTextualApp) -> None:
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
