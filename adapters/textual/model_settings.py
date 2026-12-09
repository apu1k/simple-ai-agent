"""Runtime settings overlay: searchable choices and setting changes."""
from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Input, Static, Tree

from runtime.privileged_turn import ELEVATED_OPERATION
from runtime.state import (
    ANTHROPIC_REASONING_EFFORTS,
    GEMINI_THINKING_LEVELS,
    OPENAI_REASONING_EFFORTS,
    ModelSettingValue,
)

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


def _enter_model_settings_mode(self: AgentTextualApp) -> None:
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


def _exit_model_settings_mode(self: AgentTextualApp) -> None:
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


def _render_model_settings_tree(self: AgentTextualApp) -> None:
    if self._mode != "model_settings_select":
        return

    options: list[tuple[str, ModelSettingValue, str, str]] = [
        ("elevated_commands", True, "Elevated commands: Enable next turn",
         ("Each request needs acceptance in pending and Windows UAC. Arm expires in 2 minutes; "
         "turn budget 30 minutes. General command execution maximum 60 seconds. "
         "Ordinary shell calls remain unelevated; arbitrary approved scripts are not sandboxed.")),
        ("elevated_commands", False, "Elevated commands: Disabled",
         "Revoke unused approvals and wake pending requests. Already launched actions are not undone."),
        ("include_diff", True, "Include diff: Enabled (True)",
         "Always include generated diffs in proposal results."),
        ("include_diff", "model", "Include diff: Model choice",
         "Include a diff only when the model requests it; each request defaults to disabled."),
        ("include_diff", False, "Include diff: Disabled (False)",
         "Never include generated diffs in proposal results."),
        ("openai_flex", True, "OpenAI Flex: Enabled (True)",
         ("Lower cost, slower responses; requires a Flex-supported OpenAI model. "
         "15-minute timeout; no automatic standard-tier fallback.")),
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
            ('Each request opens a full review on the Windows host desktop and still requires UAC. '
            'Arm expires in 2 minutes. Ordinary shell calls remain unelevated.'),
        )
    elif not can_arm:
        options = [option for option in options if option[0] != 'elevated_commands']
        options.insert(0, (
            'elevated_commands', True, 'Elevated commands: Enable next turn (unavailable)',
            ('This backend has no Windows desktop reviewer. Restart with the standard Windows launcher '
            'or use terminal Textual in local mode.'),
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


def _submit_model_setting_selection(self: AgentTextualApp) -> None:
    if not self._visible_model_setting_matches:
        return  # Keep the empty-search or local-only explanation visible.
    if len(self._visible_model_setting_matches) != 1:
        self.query_one("#model_settings_header", Static).update(
            f"{len(self._visible_model_setting_matches)} matches. Narrow the search to one or select a tree item."
        )
        return
    self._set_model_setting(*self._visible_model_setting_matches[0])


def _set_model_setting(self: AgentTextualApp, key: str, value: ModelSettingValue) -> None:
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


def _set_include_diff_setting(self: AgentTextualApp, value: bool | Literal["model"]) -> None:
    label = "enabled" if value is True else "model choice" if value == "model" else "disabled"
    self._exit_model_settings_mode()
    self._append_chat("System", f"Proposal diff results set to {label}.")
