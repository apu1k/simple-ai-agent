from pathlib import Path

import pytest

from core.tool_registry import registry
from runtime.prompt import (
    build_system_prompt,
    load_living_memory_section,
    without_runtime_snapshot,
)
from runtime.state import AgentState, ModelConfig
from tools.knowledge import memory_tools
from tools.knowledge.memory_store import (
    PROFILE_HEADER,
    MemoryStore,
    load_living_memory_prompt_block,
)


@pytest.fixture
def head_tools():
    return registry.select(
        (memory_tools.memory_save.__name__, memory_tools.memory_list.__name__)
    )


def test_prompt_includes_human_profile_and_active_pinned_or_profile_memories(
    tmp_path, head_tools
):
    store = MemoryStore(tmp_path)
    old = store.save("Superseded context", pinned=True)
    store.save("Current pinned decision", "decision", pinned=True, supersedes_id=old)
    store.save("An unpinned profile detail", "profile")
    store.save("Unpinned extra fact")
    store.forget(store.save("Forgotten context", "profile"))
    store.path.with_name("profile.md").write_text(
        "### Workspace\n\nUse local services.", encoding="utf-8"
    )
    state = AgentState(
        cwd=tmp_path,
        model_config=ModelConfig(
            "test", "Test", "test", None, None, "chat_completions"
        ),
    )

    prompt = build_system_prompt(state, use_native_tools=True, tool_registry=head_tools)

    assert prompt.count(PROFILE_HEADER) == 1
    assert "Living Memory guidance:" in prompt
    assert "### Workspace\n\nUse local services." in prompt
    assert "- Current pinned decision" in prompt
    assert "- An unpinned profile detail" in prompt
    assert "Superseded context" not in prompt
    assert "Forgotten context" not in prompt
    assert "Unpinned extra fact" not in prompt
    assert PROFILE_HEADER in without_runtime_snapshot(prompt)
    assert PROFILE_HEADER not in build_system_prompt(
        state, tool_registry=head_tools.select(())
    )


def test_native_prompt_without_state_is_opt_in_and_fresh_profile_is_empty(
    tmp_path, head_tools
):
    assert load_living_memory_prompt_block(tmp_path) == ""
    assert not list(tmp_path.iterdir())
    previous_prompt = build_system_prompt(
        use_native_tools=True, tool_registry=head_tools
    )
    assert "Living Memory guidance:" not in previous_prompt
    assert PROFILE_HEADER not in previous_prompt

    MemoryStore(tmp_path).save("Pinned memory for stateless callers", pinned=True)
    assert (
        build_system_prompt(use_native_tools=True, tool_registry=head_tools)
        == previous_prompt
    )
    section = load_living_memory_section(tmp_path, head_tools)
    assert section and section in build_system_prompt(
        use_native_tools=True, tool_registry=head_tools, cwd=tmp_path
    )
    assert "Pinned memory for stateless callers" in section
    assert load_living_memory_section(tmp_path, head_tools.select(())) == ""


def test_prompt_block_respects_character_budget_and_ignores_whitespace_profile(
    tmp_path: Path,
):
    store = MemoryStore(tmp_path)
    store.save("A long memory " + "about the project " * 100, pinned=True)
    store.path.with_name("profile.md").write_text(" \n\t", encoding="utf-8")

    block = load_living_memory_prompt_block(tmp_path, max_chars=100)

    assert block.startswith(PROFILE_HEADER + "\n\n- A long memory")
    assert block.endswith("…")
    assert len(block) <= 100
    assert load_living_memory_prompt_block(tmp_path, max_chars=5) == ""
