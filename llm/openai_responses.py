"""
llm/openai_responses.py

OpenAI Responses API client.
Implements llm/base.py LLMClient protocol.
"""

import json
import sys
from collections.abc import Callable
from hashlib import sha256
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from openai import OpenAI

from llm.base import LLMResponse, NativeToolCall, NativeToolOutput
from llm.openai_flex import create_openai_request, flex_request_options
from llm.openai_reasoning import reasoning_request_options
from llm.providers import ProviderConfig
from llm.responses_transcript import (
    entry,
    for_responses,
    output_items,
    replay_scope,
    validate_output,
)
from llm.worker_limits import WorkerRequestLimits

if TYPE_CHECKING:
    from runtime.state import ModelSettings
from config.settings import DEBUG_LOGS

REQUEST_TIMEOUT_SECONDS = 180.0


class OpenAIResponsesClient:
    """LLM client using the OpenAI Responses API."""

    def __init__(self, provider: ProviderConfig):
        if provider.base_url:
            self._client = OpenAI(api_key=provider.api_key, base_url=provider.base_url)
        else:
            self._client = OpenAI(api_key=provider.api_key)
        self._model = provider.default_model
        self._base_url = str(self._client.base_url)
        self.replay_scope = replay_scope(self._base_url, provider.key, self._model)
        self._local_replay_enabled = False
        self._model_settings: ModelSettings | None = None
        self._last_response_id: str | None = None
        self._last_instructions = ""
        self._last_tools: list[dict] | None = None
        self._last_tool_choice: str | dict | None = None
        self.last_usage = None  # Usage from the most recent provider response, if present.
        self._worker_limits: WorkerRequestLimits | None = None

    def configure_model_settings(self, settings: "ModelSettings | None") -> None:
        """Bind live runtime preferences without resetting the response chain."""
        self._model_settings = settings

    def configure_worker_limits(self, limits: WorkerRequestLimits) -> None:
        """Bind one job's remaining deadline, output bound and zero SDK retries."""
        if not isinstance(limits, WorkerRequestLimits):
            raise ValueError("worker limits are required")
        self._client = self._client.with_options(max_retries=0)
        self._worker_limits = limits

    @property
    def supports_native_tools(self) -> bool:
        """OpenAI Responses API supports native tool calling."""
        return True
    
    @property
    def supports_native_tool_outputs(self) -> bool:
        """Responses API supports structured tool-output continuation."""
        return True

    @property
    def local_replay_configured(self) -> bool:
        return self._local_replay_enabled

    @property
    def api_type(self) -> str:
        """Return the API type for this client."""
        return "responses"

    @property
    def has_provider_managed_context(self) -> bool:
        return self._last_response_id is not None

    def enable_local_replay(self) -> None:
        """Use stateless replay on the direct OpenAI endpoint when durably hosted."""
        url = urlsplit(self._base_url)
        self._local_replay_enabled = url.scheme == "https" and url.hostname == "api.openai.com"

    @property
    def uses_local_replay(self) -> bool:
        # Restored legacy chains keep running until an explicit context reset
        # or model switch. They cannot be retroactively reconstructed losslessly.
        return self._local_replay_enabled and self._last_response_id is None

    def chat_replay(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None,
        tool_choice: str | dict | None,
        on_output: Callable[[dict], None],
    ) -> str | LLMResponse:
        """Send local items only, then record the returned items before dispatch."""
        if not self.uses_local_replay:
            raise ValueError("Local Responses replay is not enabled for this conversation")
        instructions = messages[0]["content"] if messages and messages[0].get("role") == "system" else ""
        kwargs = {
            "model": self._model, "instructions": instructions,
            "input": for_responses(messages, self.replay_scope), "store": False,
            "include": ["reasoning.encrypted_content"], "timeout": REQUEST_TIMEOUT_SECONDS,
        }
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        kwargs.update(flex_request_options(self._base_url, self._model_settings))
        kwargs.update(reasoning_request_options(self._base_url, self._model_settings, "responses"))
        if self._worker_limits is not None:
            kwargs["max_output_tokens"] = self._worker_limits.max_output_tokens
            kwargs["timeout"] = self._worker_limits.timeout(REQUEST_TIMEOUT_SECONDS)
        self._debug_log_response_request_tools("chat_replay", kwargs)
        self.last_usage = None
        response = create_openai_request(
            self._client, "responses", kwargs, allow_flex_retries=self._worker_limits is None,
        )
        self.last_usage = getattr(response, "usage", None)
        items = output_items(response)
        on_output(entry("output", self.replay_scope, items))
        validate_output(items, getattr(response, "status", None))
        return self._parse_response(response)

    def reset_conversation(self) -> None:
        """Clear stateful Responses API continuation state."""
        self._last_response_id = None
        self._last_instructions = ""
        self._last_tools = None
        self._last_tool_choice = None

    def export_conversation(self) -> dict:
        """Only a finalized runtime checkpoint may retain this continuation."""
        return {
            "version": 1, "model": self._model,
            "endpoint": sha256(self._base_url.encode()).hexdigest(),
            "response_id": self._last_response_id,
        }

    def restore_conversation(self, saved: dict) -> None:
        if (saved.get("version") != 1 or saved.get("model") != self._model
                or saved.get("endpoint") != sha256(self._base_url.encode()).hexdigest()):
            raise ValueError("Provider continuation no longer matches the configured endpoint/model")
        identity = saved.get("response_id")
        if identity is not None and (not isinstance(identity, str) or not identity or len(identity) > 512):
            raise ValueError("Invalid saved response identifier")
        self.reset_conversation()
        self._last_response_id = identity

    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None
    ) -> str | LLMResponse:
        """Send messages to OpenAI Responses API and return the response.
        
        Args:
            messages: Conversation history with role/content dicts.
            tools: Optional tool definitions for native tool calling.
            tool_choice: How to use tools ("auto", "required", "none", or specific).
        
        Returns:
            LLMResponse with tool_calls if tools were called,
            or str for content-only responses.
        """
        instructions, input_messages = self._split_messages(messages)
        
        # Build request kwargs.
        #
        # Responses API is stateful when previous_response_id is supplied.
        # On the first call, send the full local transcript. On later calls,
        # continue the stored response chain and send only the latest message
        # delta. This preserves native tool-call/tool-output context across
        # normal follow-up turns instead of relying on local text replay.
        kwargs = {
            "model": self._model,
            "instructions": instructions,
            "timeout": REQUEST_TIMEOUT_SECONDS,
        }
        if self._last_response_id:
            kwargs["previous_response_id"] = self._last_response_id
            kwargs["input"] = input_messages[-1:] if input_messages else []
        else:
            kwargs["input"] = input_messages
        
        # Cache the latest native-tool configuration so Responses tool-output
        # continuations can resend the same schemas. Responses API calls that use
        # previous_response_id should not rely on provider-side memory of tool schemas.
        self._last_instructions = instructions
        self._last_tools = tools
        self._last_tool_choice = tool_choice

        # Add native tool parameters if provided
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        
        # Responses API is stateful - store=True keeps conversation state
        # so tool results can be submitted back with the response ID
        kwargs["store"] = True
        
        kwargs.update(flex_request_options(self._base_url, self._model_settings))
        kwargs.update(reasoning_request_options(
            self._base_url, self._model_settings, "responses",
        ))
        if self._worker_limits is not None:
            kwargs["max_output_tokens"] = self._worker_limits.max_output_tokens
            kwargs["timeout"] = self._worker_limits.timeout(float(kwargs["timeout"]))
        self._debug_log_response_request_tools("chat", kwargs)
        self.last_usage = None
        response = create_openai_request(
            self._client, "responses", kwargs,
            allow_flex_retries=self._worker_limits is None,
        )
        self.last_usage = getattr(response, "usage", None)
        self._last_response_id = response.id
        return self._parse_response(response)

    def submit_tool_outputs(self, tool_outputs: list[NativeToolOutput]) -> str | LLMResponse:
        """Submit function_call_output items to continue Responses API tool loop."""
        if not self._last_response_id:
            raise ValueError("No previous response id available for tool-output continuation.")

        input_items = [
            {
                "type": "function_call_output",
                "call_id": t.call_id,
                "output": t.output,
            }
            for t in tool_outputs
        ]

        kwargs = {
            "model": self._model,
            "previous_response_id": self._last_response_id,
            "input": input_items,
            # Responses does not inherit instructions from previous_response_id.
            "instructions": self._last_instructions,
            "timeout": REQUEST_TIMEOUT_SECONDS,
            "store": True,
        }

        # Resend the same native-tool configuration used by chat(). This is
        # important for multi-step tool chains such as:
        # search/read -> propose_file_edit.
        if self._last_tools is not None:
            kwargs["tools"] = self._last_tools
        if self._last_tool_choice is not None:
            kwargs["tool_choice"] = self._last_tool_choice

        kwargs.update(flex_request_options(self._base_url, self._model_settings))
        kwargs.update(reasoning_request_options(
            self._base_url, self._model_settings, "responses",
        ))
        if self._worker_limits is not None:
            kwargs["max_output_tokens"] = self._worker_limits.max_output_tokens
            kwargs["timeout"] = self._worker_limits.timeout(float(kwargs["timeout"]))
        self._debug_log_response_request_tools("submit_tool_outputs", kwargs)
        self.last_usage = None
        response = create_openai_request(
            self._client, "responses", kwargs,
            allow_flex_retries=self._worker_limits is None,
        )
        self.last_usage = getattr(response, "usage", None)
        self._last_response_id = response.id
        return self._parse_response(response)

    def _debug_log_response_request_tools(self, label: str, kwargs: dict) -> None:
        """Log the actual tool schemas sent to the Responses API request."""
        if not DEBUG_LOGS:
            return

        tools = kwargs.get("tools") or []
        names = []

        for item in tools:
            if not isinstance(item, dict):
                continue

            if item.get("type") != "function":
                continue

            # Responses schema uses top-level name.
            if isinstance(item.get("name"), str):
                names.append(item["name"])
                continue

            # Chat Completions schema uses nested function.name. Include this
            # defensively so diagnostics are useful if the wrong schema leaks in.
            function = item.get("function")
            if isinstance(function, dict) and isinstance(function.get("name"), str):
                names.append(function["name"])

        print(
            f"[debug] RESPONSES REQUEST {label}: "
            f"previous_response_id={bool(kwargs.get('previous_response_id'))} "
            f"tool_count={len(tools)} "
            f"tools={names}",
            file=sys.stderr,
        )

    def _parse_response(self, response) -> str | LLMResponse:
        """Parse Responses API output into unified LLMResponse/string."""
        tool_calls = []
        content_parts = []
        seen_types: list[str] = []
        unknown_types: list[str] = []

        for item in response.output:
            item_type = getattr(item, "type", "<missing>")
            seen_types.append(item_type)

            if item_type == "function_call":
                args = json.loads(item.arguments) if isinstance(item.arguments, str) else (item.arguments or {})
                call_id = getattr(item, "call_id", None) or item.id
                tool_calls.append(NativeToolCall(
                    id=call_id,
                    name=item.name,
                    arguments=args,
                ))
            elif item_type == "message":
                for content in item.content:
                    if hasattr(content, "text") and content.text:
                        content_parts.append(content.text)
            else:
                unknown_types.append(item_type)

        if DEBUG_LOGS and unknown_types:
            print(
                "[debug] RESPONSES PARSE: unknown output item types "
                f"{sorted(set(unknown_types))} "
                f"response_id={getattr(response, 'id', None)}",
                file=sys.stderr,
            )

        if tool_calls:
            return LLMResponse(
                content="\n".join(content_parts) if content_parts else None,
                tool_calls=tool_calls,
            )

        if response.output_text:
            return response.output_text

        if DEBUG_LOGS and getattr(response, "output", None):
            print(
                "[debug] RESPONSES PARSE: empty output_text with non-empty output items "
                f"types={seen_types} response_id={getattr(response, 'id', None)}",
                file=sys.stderr,
            )

        return ""

    @staticmethod
    def _split_messages(messages: list[dict]) -> tuple[str, list[dict]]:
        """Separate system messages from Responses-compatible input messages."""
        instructions = []
        input_messages = []

        for msg in messages:
            role = msg.get("role")
            content = msg.get("content", "") or ""

            if role == "system":
                instructions.append(content)
                continue

            if role in {"user", "assistant"}:
                input_messages.append({"role": role, "content": content})
                continue

            if role == "tool":
                name = msg.get("name", "tool")
                input_messages.append({
                    "role": "user",
                    "content": f"TOOL RESULT ({name}): {content}",
                })

        return "\n\n".join(instructions), input_messages
