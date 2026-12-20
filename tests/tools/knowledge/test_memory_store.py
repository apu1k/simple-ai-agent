import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from llm import providers
from tools.knowledge import memory_store, memory_tools
from tools.knowledge.memory_store import MemoryStore, iter_memory_file
from tools.knowledge.stores.local import SimpleMemoryStore


def test_structured_write_preserves_legacy_lines_and_search_compatibility(tmp_path):
    store = MemoryStore(tmp_path)
    store.path.parent.mkdir(parents=True)
    legacy = (
        'Explicit legacy fact.\n\n{"text":"Previous JSON fact","tags":["Archive"]}\n'
    )
    store.path.write_text(legacy, encoding="utf-8")

    memory_id = store.save(
        " Prefer café over tea. ", "Preference", [" Drinks ", "DRINKS", " Café "], True
    )

    persisted = store.path.read_text(encoding="utf-8")
    assert persisted.startswith(legacy)
    record = json.loads(persisted.splitlines()[-1])
    created_at = record["created_at"]
    assert datetime.fromisoformat(created_at).tzinfo == UTC
    assert record == {
        "id": memory_id,
        "content": "Prefer café over tea.",
        "category": "preference",
        "tags": ["drinks", "café"],
        "pinned": True,
        "active": True,
        "superseded_by": None,
        "created_at": created_at,
        "updated_at": created_at,
    }
    assert memory_id.startswith("mem_") and len(memory_id) == 16
    assert [line for line, _, _ in iter_memory_file(store.path)] == [1, 3, 4]
    assert (
        SimpleMemoryStore(store.path).search("café")[0]["metadata"]["id"] == memory_id
    )


def test_tools_update_supersede_list_and_forget(tmp_path, monkeypatch):
    state = SimpleNamespace(cwd=tmp_path)
    store = MemoryStore(tmp_path)
    calls = []
    monkeypatch.setattr(
        memory_tools.runtime, "schedule_memory_sync", lambda *args, **_: calls.append(args)
    )
    timestamps = iter([f"2025-01-01T00:00:0{n}+00:00" for n in range(4)])
    monkeypatch.setattr(memory_store, "_utc_now", lambda: next(timestamps))

    old = json.loads(
        memory_tools.memory_save(state, "Original", "decision", pinned=True)
    )["id"]
    new = json.loads(
        memory_tools.memory_save(state, "Replacement", "decision", supersedes_id=old)
    )["id"]
    response = memory_tools.memory_update(
        state, new, content="Corrected", tags=["WORK"], pinned=True
    )
    assert json.loads(response) == {"status": "updated", "id": new}
    listed = json.loads(
        memory_tools.memory_list(state, category="decision", pinned_only=True)
    )
    assert listed["memories"][0]["id"] == new
    assert listed["memories"][0]["tags"] == ["work"]
    assert len(listed["memories"]) == 1
    assert not json.loads(memory_tools.memory_list(state, category="fact"))["memories"]

    response = memory_tools.memory_forget(state, new, "No longer relevant")
    assert json.loads(response) == {"status": "forgotten", "id": new}
    assert json.loads(memory_tools.memory_list(state)) == {"memories": []}
    audit = json.loads(memory_tools.memory_list(state, include_inactive=True, limit=1))
    assert [record["id"] for record in audit["memories"]] == [new]
    assert audit["memories"][0]["active"] is False

    prior, current = [
        json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()
    ]
    assert prior["superseded_by"] == new
    assert prior["active"] is False
    assert current["content"] == "Corrected"
    assert current["created_at"] == "2025-01-01T00:00:01+00:00"
    assert current["updated_at"] == "2025-01-01T00:00:03+00:00"
    assert current["forgotten_reason"] == "No longer relevant"
    assert calls == [
        (store.path, old),
        (store.path, old, new),
        (store.path, new),
        (store.path, new),
    ]
    with pytest.raises(ValueError, match="No active memory"):
        memory_tools.memory_update(state, old, pinned=False)
    assert len(calls) == 4


def test_secret_guard_refuses_content_tags_and_audit_note_without_changing_file(
    tmp_path, monkeypatch
):
    store = MemoryStore(tmp_path)
    configured_key = "configured-example-secret"
    monkeypatch.setattr(
        providers, "PROVIDERS", {"test": SimpleNamespace(api_key=configured_key)}
    )
    known_id = store.save("Harmless fact")
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="configured API keys"):
        store.save(f"Provider access: {configured_key}", supersedes_id=known_id)
    with pytest.raises(ValueError, match="private keys"):
        store.update(known_id, content="-----BEGIN OPENSSH PRIVATE KEY-----\nexample")
    with pytest.raises(ValueError, match="configured API keys"):
        store.update(known_id, tags=[configured_key])
    with pytest.raises(ValueError, match="configured API keys"):
        store.forget(known_id, reason=configured_key)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize(
    "header", ["-----BEGIN PRIVATE KEY-----", "-----BEGIN PGP PRIVATE KEY BLOCK-----"]
)
def test_missing_providers_do_not_disable_private_key_guard(
    tmp_path, monkeypatch, header
):
    monkeypatch.delattr(providers, "PROVIDERS")
    store = MemoryStore(tmp_path)
    store.save("No provider needed")
    with pytest.raises(ValueError, match="private keys"):
        store.save(header)


@pytest.mark.parametrize("content", ["  ", "x" * 2001, "\ud800"])
def test_invalid_content_does_not_create_file(tmp_path, content):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError, match="Memory content"):
        store.save(content)
    assert not store.path.exists()


def test_concurrent_writers_keep_all_entries_and_never_publish_partial_lines(tmp_path):
    def save(index: int) -> str:
        return MemoryStore(tmp_path).save(f"Concurrent write {index}")

    store = MemoryStore(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = [pool.submit(save, index) for index in range(40)]
        for _ in range(10):
            assert all(
                metadata["id"] for _, _, metadata in iter_memory_file(store.path)
            )
        ids = {job.result() for job in pending}
    assert len(ids) == 40
    assert {metadata["id"] for _, _, metadata in iter_memory_file(store.path)} == ids
    assert list(store.path.parent.iterdir()) == [store.path]


def test_failed_replace_preserves_previous_file_and_cleans_up_temp_file(
    tmp_path, monkeypatch
):
    store = MemoryStore(tmp_path)
    store.save("Original content")
    before = store.path.read_bytes()

    def fail_replace(*args):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(memory_store.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failure"):
        store.save("Do not publish this")
    assert store.path.read_bytes() == before
    assert list(store.path.parent.iterdir()) == [store.path]


def test_unicode_line_separators_stay_inside_one_jsonl_record(tmp_path):
    store = MemoryStore(tmp_path)
    content = "First café\u0085Second café\u2028Third café\u2029Last café"
    store.save(content)
    assert len(store.path.read_text(encoding="utf-8").splitlines()) == 1
    assert SimpleMemoryStore(store.path).search("Last café")[0]["content"] == content
