"""Pending-request overlay: selection, exact review display, and decisions."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.text import Text
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Input, Static

from adapters.textual.approval_review import render_privileged_review
from runtime.privileged_turn import PendingPrivilege

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


def _pending_entries(self: AgentTextualApp) -> dict[int | str, Any]:
    return {identity: edit for identity, edit in self.runtime.pending().items()}


def _enter_pending_select_mode(self: AgentTextualApp) -> None:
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


def _exit_pending_select_mode(self: AgentTextualApp) -> None:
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


def _set_pending_header(self: AgentTextualApp, text: str) -> None:
    self.query_one("#pending_header", Static).update(text)


def _render_pending_view(self: AgentTextualApp) -> None:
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


def _render_pending_list(self: AgentTextualApp) -> None:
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


def _render_pending_diff(self: AgentTextualApp) -> None:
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

    label = {'git_commit': 'Git commit', 'git_push': 'Git push', 'sandbox_job': 'Sandbox job',
             'sandbox_apply': 'Sandbox apply', 'runtime_promote': 'LIVE RUNTIME PROMOTION'}.get(edit.kind, 'Edit')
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
        if line.startswith(("+++", "---")):
            diff_render.append(line, style=file_style)
        elif line.startswith("@@"):
            diff_render.append(line, style=hunk_style)
        elif line.startswith("+"):
            diff_render.append(line, style=add_style)
        elif line.startswith("-"):
            diff_render.append(line, style=del_style)
        elif line.startswith(("diff ", "index ")):
            diff_render.append(line, style=meta_style)
        else:
            diff_render.append(line)

    renderable = Group(metadata, diff_render)
    self.query_one("#pending_diff", Static).update(renderable)
    self.query_one("#pending_diff_scroll", VerticalScroll).scroll_home(animate=False)


def _selected_pending_edit(self: AgentTextualApp):
    if self._selected_pending_id is None:
        return None
    return self._pending_entries().get(self._selected_pending_id)


def _select_pending_index(self: AgentTextualApp, index: int) -> None:
    if not self._visible_pending_ids:
        return
    index = max(0, min(index, len(self._visible_pending_ids) - 1))
    self._selected_pending_id = self._visible_pending_ids[index]
    self._render_pending_list()
    self._render_pending_diff()


def _move_pending_selection(self: AgentTextualApp, delta: int) -> None:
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


def _scroll_pending_diff(self: AgentTextualApp, amount: int) -> None:
    try:
        self.query_one("#pending_diff_scroll", VerticalScroll).scroll_relative(y=amount, animate=False)
    except Exception:  # noqa: BLE001, S110
        pass


def _approve_selected_pending(self: AgentTextualApp) -> None:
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


def _reject_selected_pending(self: AgentTextualApp) -> None:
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
