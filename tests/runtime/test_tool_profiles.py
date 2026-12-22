"""Tests for explicit, fail-closed agent capability profiles."""

import pytest

from core.tool_registry import ToolRegistry, ToolSpec
from night_shifts.worker_capabilities import RUN_COMMAND_TOOL, worker_tool_names
from runtime.prompt import build_system_prompt
from runtime.tool_profiles import (
    AgentProfile,
    build_profile_registry,
    profile_tool_names,
)


def _source_registry() -> ToolRegistry:
    source = ToolRegistry()
    names = {
        name
        for profile in AgentProfile
        for name in profile_tool_names(profile)
    }
    for name in sorted(names):
        source.register(
            ToolSpec(
                name=name,
                function=lambda: None,
                description=f"Description for {name}",
                parameters={},
            )
        )
    return source


def test_registry_select_returns_independent_allowlist():
    source = _source_registry()

    selected = source.select(("pwd", "read_file"))

    assert selected.names() == ["pwd", "read_file"]
    assert "search_text" not in selected
    assert len(source.names()) > len(selected.names())


def test_registry_select_fails_closed_for_unknown_tool():
    with pytest.raises(ValueError, match="unknown_tool"):
        _source_registry().select(("pwd", "unknown_tool"))


def test_worker_profiles_do_not_receive_head_only_or_mutation_tools():
    source = _source_registry()
    read_only = build_profile_registry(
        AgentProfile.READ_ONLY_WORKER,
        source_registry=source,
    )
    reviewer = build_profile_registry(
        AgentProfile.REVIEW_WORKER,
        source_registry=source,
    )

    for restricted in (read_only, reviewer):
        assert "propose_file_edit" not in restricted
        assert "create_file" not in restricted
        assert "delete_path" not in restricted
        assert "http_get" not in restricted

    assert "knowledge_search" in read_only
    assert "run_shell_command" not in read_only
    assert "run_shell_command" in reviewer


def test_git_proposal_and_general_elevation_are_head_only():
    source = _source_registry()
    for profile in AgentProfile:
        names = build_profile_registry(profile, source_registry=source).names()
        assert ('propose_git_commit' in names) is (profile == AgentProfile.HEAD)
        assert ('propose_git_push' in names) is (profile == AgentProfile.HEAD)
        assert ('run_elevated_shell_command' in names) is (profile == AgentProfile.HEAD)
        assert 'collect_privileged_host_evidence' not in names
        assert 'inspect_privileged_image_copy' not in names


def test_sandbox_tools_are_head_only():
    from core.tool_registry import registry
    from tools.system import sandbox

    names = {'sandbox_preview', 'propose_sandbox_job', 'propose_sandbox_apply',
             'sandbox_status', 'sandbox_cancel', 'sandbox_steer', 'sandbox_resume', 'sandbox_review'}
    source = _source_registry()
    for name in names:
        spec = registry.get(name)
        assert spec is not None and spec.function is getattr(sandbox, name)
    for profile in AgentProfile:
        selected = set(build_profile_registry(profile, source_registry=source).names())
        assert selected & names == (names if profile is AgentProfile.HEAD else set())


def test_coding_worker_has_code_tools_but_not_head_network_tools():
    coding = build_profile_registry(
        AgentProfile.CODING_WORKER,
        source_registry=_source_registry(),
    )

    assert "read_file" in coding
    assert "propose_file_edit" in coding
    assert "run_shell_command" in coding
    assert "knowledge_search" not in coding
    assert "http_get" not in coding


def test_prompt_describes_only_tools_in_assigned_registry():
    selected = _source_registry().select(("pwd", "read_file"))

    prompt = build_system_prompt(
        use_native_tools=True,
        tool_registry=selected,
    )

    assert "- pwd()" in prompt
    assert "- read_file()" in prompt
    assert "knowledge_search" not in prompt
    assert "Knowledge response-mode policy" not in prompt


def test_host_and_guest_worker_profiles_have_explicitly_aligned_command_access():
    """Equivalent capabilities stay aligned without sharing implementations."""

    for profile in (
        AgentProfile.CODING_WORKER,
        AgentProfile.READ_ONLY_WORKER,
        AgentProfile.REVIEW_WORKER,
    ):
        host_has_shell_tool = "run_shell_command" in profile_tool_names(profile)
        guest_has_command_tool = RUN_COMMAND_TOOL in worker_tool_names(profile.value)
        assert host_has_shell_tool is guest_has_command_tool


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError, match="Unknown agent profile"):
        profile_tool_names("administrator")
    with pytest.raises(ValueError, match="Unknown worker profile"):
        worker_tool_names("administrator")


def test_memory_tools_and_mutations_are_exclusive_to_head():
    from core.tool_registry import registry
    from llm.schema import build_tools_list
    from tools.knowledge import memory_tools

    memory_names = {"memory_save", "memory_update", "memory_forget", "memory_list"}
    for name in memory_names:
        spec = registry.get(name)
        assert spec is not None and spec.function is getattr(memory_tools, name)
        assert spec.requires_state
    schemas = {
        tool["name"]: tool["parameters"]
        for tool in build_tools_list(registry.select(sorted(memory_names)), api_type="responses")
    }
    assert schemas["memory_save"]["required"] == ["content"]
    assert schemas["memory_save"]["properties"]["tags"]["items"]["type"] == "string"
    assert schemas["memory_update"]["required"] == ["memory_id"]
    assert schemas["memory_update"]["properties"]["pinned"]["type"] == "boolean"
    assert schemas["memory_forget"]["required"] == ["memory_id"]
    assert schemas["memory_list"]["required"] == []
    assert schemas["memory_list"]["properties"]["limit"]["type"] == "integer"

    source = _source_registry()
    for profile in AgentProfile:
        selected = set(build_profile_registry(profile, source_registry=source).names())
        assert selected & memory_names == (memory_names if profile is AgentProfile.HEAD else set())
