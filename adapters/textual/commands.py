"""Textual command dispatch and input completion."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from textual import work
from textual.widgets import Input

from adapters.textual.safety_overlay import safety_summary

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


INPUT_COMMANDS = [
    "\\help",
    "\\models",
    "\\settings",
    "\\pending",
    "\\safety",
    "\\autoapply",
    "\\sandbox_dismiss",
    "\\steer",
    "\\resume",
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


RESUME_OPTIONS = "[--steps N] [--tools N] [--hours H] [--cost USD]"


def _resume_args(options: list[str]) -> dict[str, int | float]:
    arguments: dict[str, int | float] = {}
    flags = {
        "--steps": ("extra_steps", 2400),
        "--tools": ("extra_tool_calls", 10000),
        "--hours": ("extra_deadline_seconds", 24),
        "--cost": ("max_cost_usd", 1000),
    }
    if len(options) % 2:
        raise ValueError("Missing option value")
    for flag, raw in zip(options[::2], options[1::2], strict=True):
        if flag not in flags:
            raise ValueError("Unknown resume option")
        key, maximum = flags[flag]
        if key in arguments:
            raise ValueError("Duplicate resume option")
        value = int(raw) if flag in {"--steps", "--tools"} else float(raw)
        if not 0 <= value <= maximum:
            raise ValueError("Resume option out of range")
        arguments[key] = value * 3600 if flag == "--hours" else value
    return arguments


@work(group="safety-command")
async def _safety_command(self: AgentTextualApp, session_id: str | None, mode: str = "status") -> None:
    async with self._safety_command_lock:
        # Never apply a queued mode change to a newly selected chat.
        if self.state.chat_session_id != session_id:
            self._append_chat("Error", "Chat changed; safety command cancelled.")
            return
        try:
            client = self.safety_client
            if mode == "status":
                status = await asyncio.to_thread(client.safety_status)
                message = safety_summary(status)
            else:
                status = await asyncio.to_thread(client.set_auto_apply_mode, mode)
                message = "Updated: " + safety_summary(status)
        except Exception as exc:  # noqa: BLE001 - keep local and remote failures in chat
            self._append_chat("Error", f"Safety: {exc}")
        else:
            if self.state.chat_session_id == session_id:
                self._append_chat("System", message)


def _handle_command(self: AgentTextualApp, text: str) -> None:
    command = text.strip().lower()

    if command == "\\help":
        self._append_chat(
            "System",
            "Supported Textual commands: \\help, \\models, \\settings, \\pending, \\chats, \\new_chat, "
            "\\history, \\reload_context, \\reload_runtime, \\compact, \\reset, \\pwd, \\cd, \\state, \\theme, \\quit\n"
            "\\safety (F6): review incidents; \\safety status: show watcher, mode and open count.\n"
            "\\autoapply [off|trusted_only|all_safe|status]: change or show the saved Head Auto-Apply mode.\n"
            "\\reload_context: reload the last 32 saved turns without intermediate tool exchanges; "
            "start a fresh provider conversation on the next message.\n"
            "\\compact: elide large tool output older than the last 3 turns now; "
            "the chat and provider conversation are kept.\n"
            "\\reset: clear model context entirely (does not reload saved turns).\n"
            "\\reload_runtime: restart the local managed Windows backend and Textual Serve; "
            "refresh your browser after they come back up.\n"
            "\\reload_runtime --check: verify the stack without draining or restarting it.\n"
            "\\sandbox_dismiss [job_id]: hide one finished worker or all "
            "visible finished workers with no pending apply or cleanup hold.\n"
            "\\steer <job_id> <message>: queue a live note for a queued, running or paused sandbox worker.\n"
            f"\\resume <job_id> {RESUME_OPTIONS}: resume a paused worker. "
            "Steps and hours add to the current limits; cost sets the USD cap.",
        )
        return

    parts = command.split()
    if parts[:1] == ["\\safety"]:
        if len(parts) == 1:
            self.action_open_safety()
        elif parts[1:] == ["status"]:
            self._safety_command(self.state.chat_session_id)
        else:
            self._append_chat("System", "Usage: \\safety [status]")
        return

    if parts[:1] == ["\\autoapply"]:
        mode = parts[1] if len(parts) > 1 else "status"
        if len(parts) > 2 or mode not in {"off", "trusted_only", "all_safe", "status"}:
            self._append_chat("System", "Usage: \\autoapply [off|trusted_only|all_safe|status]")
        else:
            self._safety_command(self.state.chat_session_id, mode)
        return

    if parts[:1] == ["\\sandbox_dismiss"]:
        if len(parts) > 2:
            self._append_chat("System", "Usage: \\sandbox_dismiss [job_id]")
        else:
            self._dismiss_sandbox_workers(text.strip().split()[1:] or None)
        return

    if parts[:1] == ["\\steer"]:
        words = text.strip().split(maxsplit=2)
        if len(words) != 3 or len(words[2]) > 4000:
            self._append_chat("System", "Usage: \\steer <job_id> <message> (up to 4000 characters)")
        else:
            self._control_sandbox_worker(self.state.chat_session_id, words[1], message=words[2])
        return

    if parts[:1] == ["\\resume"]:
        words = text.split()
        try:
            if len(words) < 2 or words[1].startswith("--"):
                raise ValueError("Missing job ID")
            arguments = _resume_args(parts[2:])
        except ValueError:
            self._append_chat("System", f"Usage: \\resume <job_id> {RESUME_OPTIONS}")
        else:
            self._control_sandbox_worker(self.state.chat_session_id, words[1], **arguments)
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


def action_input_complete_command(self: AgentTextualApp) -> None:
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


def _apply_command_completion(self: AgentTextualApp, text: str) -> None:
    input_widget = self.query_one("#input", Input)
    input_widget.value = text
    input_widget.cursor_position = len(text)
    input_widget.focus()


def _reset_command_completion(self: AgentTextualApp) -> None:
    self._command_completion_prefix = ""
    self._command_completion_matches = []
    self._command_completion_index = -1


def _longest_common_prefix(self: AgentTextualApp, values: list[str]) -> str:
    if not values:
        return ""

    prefix = values[0]
    for value in values[1:]:
        while not value.startswith(prefix):
            prefix = prefix[:-1]
            if not prefix:
                return ""
    return prefix
