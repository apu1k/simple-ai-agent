"""Keep native prompts compact without losing tool policy or live state."""

import json
from copy import deepcopy

import pytest

from core.tool_registry import ToolRegistry, ToolSpec
from llm.base import LLMResponse, NativeToolCall
from runtime.bootstrap import create_agent
from runtime.chat_store import ChatStore
from runtime.privileged_turn import ELEVATED_OPERATION
from runtime.prompt import build_system_prompt
from runtime.state import AgentState, ModelConfig


class RecordingClient:
    api_type = "chat_completions"
    supports_native_tool_outputs = False

    def __init__(self, native: bool, *replies: str | LLMResponse):
        self.supports_native_tools = native
        self.replies = iter(replies)
        self.requests: list[tuple[list[dict], list[dict] | None]] = []

    def chat(self, messages, tools=None, tool_choice=None):
        self.requests.append((deepcopy(messages), tools))
        return next(self.replies, "done")

    def submit_tool_outputs(self, tool_outputs):
        pytest.fail("this client continues through chat messages")


@pytest.mark.parametrize("native", [False, True], ids=["json", "native"])
def test_provider_gets_one_live_runtime_block_even_after_cd_switch_and_reset(native, tmp_path):
    initial = tmp_path / "initial"
    child = tmp_path / "child"
    state = AgentState(
        cwd=initial,
        model_config=ModelConfig("old", "Old provider", "old-model", None, None, "chat_completions"),
        chat_store=ChatStore(tmp_path / "history"),
    )
    tools = ToolRegistry()

    def cd(state: AgentState) -> str:
        state.cwd = child
        return "changed directory"

    tools.register(ToolSpec("cd", cd, "Change working directory.", {}, requires_state=True))
    cd_reply = (
        LLMResponse(content=None, tool_calls=[NativeToolCall("call-cd", "cd", {})])
        if native else json.dumps({"action": "cd", "input": {}})
    )
    llm = RecordingClient(native, cd_reply)
    standalone = build_system_prompt(state, use_native_tools=native, tool_registry=tools)
    header = "Current local agent runtime state:"
    assert standalone.count(header) == 1
    assert f"- current working directory: {initial}\n" in standalone
    assert "- selected model: old-model\n" in standalone
    agent = create_agent(state=state, llm=llm, tool_registry=tools)

    def check_request(request, cwd):
        messages, schemas = request
        [system] = [m["content"] for m in messages if m["role"] == "system"]
        assert sum((m.get("content") or "").count(header) for m in messages) == 1
        assert f"- current working directory: {cwd}\n" in system
        assert system.count("- current working directory:") == 1
        assert "Available tools:" in system
        assert "Filesystem behavior:" in system
        assert system.count("call pwd().") == 1
        assert (schemas is not None) is native
        return system

    assert agent.step("Change directories.") == "done"
    assert len(llm.requests) == 2
    first = check_request(llm.requests[0], initial)
    assert "- selected provider: Old provider\n" in first
    assert "- proposal diff results: disabled" in first
    check_request(llm.requests[1], child)

    state.model_config = ModelConfig("new", "New provider", "new-model", None, None, "chat_completions")
    new_llm = RecordingClient(native)
    switched_prompt = build_system_prompt(state, use_native_tools=native, tool_registry=tools)
    agent.set_llm(new_llm, system_prompt=switched_prompt)
    state.model_settings.include_diff = "model"
    state.privileged_turn.arm(ELEVATED_OPERATION)

    assert agent.step("Continue.") == "done"
    switched = check_request(new_llm.requests[-1], child)
    assert "- selected provider: New provider\n" in switched
    assert "- selected model: new-model\n" in switched
    assert "- proposal diff results: model choice" in switched
    assert "- elevated requests: active" in switched
    assert "Old provider" not in switched and "old-model" not in switched

    agent.reset(switched_prompt)
    state.cwd = initial
    assert agent.step("Start over.") == "done"
    reset = check_request(new_llm.requests[-1], initial)
    assert "- elevated requests: active" not in reset


def test_native_prompt_only_lists_assigned_names_and_retains_full_policy():
    source = ToolRegistry()
    names = ("pwd", "read_file", "knowledge_search", "ls", "file_info", "find_files", "search_text")
    description = "Read local information and report the result without changing any files."
    parameter_description = "Relative path resolved against the working directory."
    source.register(ToolSpec("pwd", lambda: "ok", "Show the current directory.", {}))
    for name in (*names[1:], "unassigned_tool"):
        source.register(ToolSpec(
            name=name,
            function=lambda **kwargs: "ok",
            description=description,
            parameters={
                "path": {"type": "string", "description": parameter_description},
                "offset": "Start reading from this position in the input.",
            },
            example={"action": name, "input": {"path": "docs/readme.txt", "offset": 10}},
        ))
    assigned = source.select(names)
    native = build_system_prompt(use_native_tools=True, tool_registry=assigned)
    parser = build_system_prompt(use_native_tools=False, tool_registry=assigned)

    native_tools, _, native_policy = native.partition("Filesystem behavior:")
    parser_tools = parser.split("Available tools:\n\n", 1)[1].split("Filesystem behavior:", 1)[0]
    assert native_tools.strip().splitlines() == ["Available tools:", "", "- pwd()", *(f"- {name}" for name in names[1:])]
    assert len(native_tools) < len(parser_tools) / 4
    assert len(native) < len(parser) / 2
    assert "unassigned_tool" not in native
    assert "Batch tool calls:" not in native
    assert "Allowed tool-call JSON root shapes:" in parser
    assert f"- read_file(path, offset): {description}" in parser
    assert f"  - path: {parameter_description}" in parser
    assert '  Example: {"action": "read_file", "input": {"path": "docs/readme.txt", "offset": 10}}' in parser
    parser_policy = parser.split("Filesystem behavior:", 1)[1]
    assert "- Use raw JSON only for tool calls." not in native_policy
    assert "- Use raw JSON only for tool calls." in parser_policy
    assert native_policy == parser_policy.replace("- Use raw JSON only for tool calls.\n", "")
    for section in ("General rules:", "Operational constraints:", "Knowledge response-mode policy:"):
        assert section in native_policy
    assert 'Use response_mode="synthesized" for ordinary knowledge searches.' in native_policy
