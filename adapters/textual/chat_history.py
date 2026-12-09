"""Chat history overlay: browse sessions, preview saved turns, and select a chat."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.text import Text
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Input, Static

from runtime.chat_store import DEFAULT_CHAT_TURN_LIMIT

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


def _set_chat_header(self: AgentTextualApp, text: str) -> None:
    self.query_one("#chat_header", Static).update(text)


def _enter_chat_select_mode(self: AgentTextualApp) -> None:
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


def _exit_chat_select_mode(self: AgentTextualApp) -> None:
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


def _render_chat_select_view(self: AgentTextualApp) -> None:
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


def _render_chat_list(self: AgentTextualApp) -> None:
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


def _scroll_chat_list_to_selected(self: AgentTextualApp, selected_index: int) -> None:
    if selected_index < 0:
        return
    try:
        scroll = self.query_one("#chat_list_scroll", VerticalScroll)
    except Exception:  # noqa: BLE001
        return

    # Keep the selected row roughly centered. This avoids fragile edge
    # detection against Textual scroll internals while keeping the selected
    # chat visible when navigating long lists.
    visible_rows = max(1, getattr(scroll.size, "height", 1) - 2)
    target_y = max(0, selected_index - (visible_rows // 2))
    scroll.scroll_to(y=target_y, animate=False)


def _selected_chat_summary(self: AgentTextualApp):
    if not self._selected_chat_session_id:
        return None
    for session in self._visible_chat_sessions:
        if session.session_id == self._selected_chat_session_id:
            return session
    return None


def _render_chat_detail(self: AgentTextualApp) -> None:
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


def _scroll_chat_history_to_bottom(self: AgentTextualApp) -> None:
    self._scroll_chat_history_to_bottom_once()
    self.call_after_refresh(self._scroll_chat_history_to_bottom_once)
    self.set_timer(0.05, self._scroll_chat_history_to_bottom_once)


def _scroll_chat_history_to_bottom_once(self: AgentTextualApp) -> None:
    try:
        self.query_one("#chat_history_scroll", VerticalScroll).scroll_end(animate=False)
    except Exception:  # noqa: BLE001, S110
        pass


def _select_chat_index(self: AgentTextualApp, index: int) -> None:
    if not self._visible_chat_sessions:
        return
    index = max(0, min(index, len(self._visible_chat_sessions) - 1))
    self._selected_chat_session_id = self._visible_chat_sessions[index].session_id
    self._render_chat_list()
    self._render_chat_detail()


def _move_chat_selection(self: AgentTextualApp, delta: int) -> None:
    if not self._visible_chat_sessions:
        return
    ids = [s.session_id for s in self._visible_chat_sessions]
    try:
        index = ids.index(self._selected_chat_session_id)
    except ValueError:
        index = 0
    self._select_chat_index(index + delta)


def _submit_chat_selection(self: AgentTextualApp) -> None:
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
