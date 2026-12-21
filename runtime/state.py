"""
runtime/state.py

AgentState holds everything the agent needs at runtime:
  - cwd:             current working directory (updated by cd tool)
  - workspace_root:  current development project (updated on workspace changes)
  - installation_root: protected live application directory
  - data_root:       persistent runtime data and configuration
  - model_config:    currently selected LLM provider + model
  - model_settings:  runtime controls for model-facing behavior
  - edit_store:      owns all pending file edits
  - chat_store:      owns persistent chat/session history
  - chat_session_id: current persistent chat session id (lazily created)

ModelConfig is a plain dataclass; it's updated when the user runs \\models.
ModelSettings is updated through the \\settings Textual UI.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from core.context_harness import ContextTelemetrySnapshot
from editing.store import EditStore
from night_shifts.storage import ToolCallStore
from runtime.chat_store import ChatStore
from runtime.privileged_turn import PrivilegedTurn

if TYPE_CHECKING:
    from runtime.head_safety import HeadSafetyController

# Per-dispatch, not a mutable role on a possibly shared session.
current_agent_profile = ContextVar("current_agent_profile", default="head")


ApiType = Literal["chat_completions", "responses", "completions", "gemini_vertex", "anthropic_messages"]
IncludeDiffSetting = bool | Literal["model"]
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
OPENAI_REASONING_EFFORTS: tuple[ReasoningEffort, ...] = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max",
)
AnthropicEffort = Literal["low", "medium", "high", "xhigh", "max"]
ANTHROPIC_REASONING_EFFORTS: tuple[AnthropicEffort, ...] = (
    "low", "medium", "high", "xhigh", "max",
)
GeminiThinkingLevel = Literal["minimal", "low", "medium", "high"]
GEMINI_THINKING_LEVELS: tuple[GeminiThinkingLevel, ...] = (
    "minimal", "low", "medium", "high",
)
ModelSettingValue = IncludeDiffSetting | ReasoningEffort | None


@dataclass
class ModelSettings:
    """Runtime settings that control model-facing behavior."""

    # True: always return proposal diffs; False: never return them;
    # "model": honor the tool call's include_diff request (default false).
    include_diff: IncludeDiffSetting = False

    # Opt in to Flex for direct OpenAI Responses/Chat Completions requests.
    # Runtime-only preference; ignored by other providers and APIs.
    openai_flex: bool = False

    # None omits the parameter (API default); "none" explicitly disables reasoning
    # where supported. Runtime-only; direct OpenAI Responses/Chat Completions only.
    openai_reasoning_effort: ReasoningEffort | None = None

    # None leaves effort and thinking at the Claude model's defaults.
    anthropic_reasoning_effort: AnthropicEffort | None = None

    # None leaves thinking at the Gemini model's default. Applies to Google AI
    # Studio (OpenAI-compatible endpoint) and Vertex Gemini requests only.
    gemini_thinking_level: GeminiThinkingLevel | None = None


@dataclass
class ModelConfig:
    provider_key: str
    provider_label: str
    model: str
    api_key: str | None
    base_url: str | None
    api_type: ApiType
    project: str | None = None
    location: str | None = None
    context_window: int | None = None


@dataclass
class AgentState:
    cwd: Path
    model_config: ModelConfig
    model_settings: ModelSettings = field(default_factory=ModelSettings)
    edit_store: EditStore = field(default_factory=EditStore)
    chat_store: ChatStore = field(default_factory=ChatStore)
    chat_session_id: str | None = None
    tool_call_store: ToolCallStore | None = None
    privileged_turn: PrivilegedTurn = field(default_factory=PrivilegedTurn)
    head_safety: "HeadSafetyController | None" = None
    auto_apply_context: Callable[[], AbstractContextManager[Callable[[int], str]]] | None = None
    context_telemetry: ContextTelemetrySnapshot = field(default_factory=ContextTelemetrySnapshot)
    installation_root: Path | None = None
    data_root: Path | None = None
    workspace_root: Path | None = None
    on_directory_changed: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        if self.workspace_root is None:
            self.workspace_root = self.cwd
        # Standalone states need not activate installation protection. Never
        # infer it from cwd: that may already be a development workspace.
        if self.installation_root is not None:
            self.installation_root = self.installation_root.absolute()
            self.edit_store.installation_root = self.installation_root
        if self.data_root is not None:
            self.data_root = self.data_root.absolute()


def runtime_data_root(state: AgentState) -> Path:
    """Allow standalone callers and minimal test states to omit a data root."""
    return getattr(state, "data_root", None) or state.cwd
