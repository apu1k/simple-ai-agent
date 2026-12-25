import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from safety import (
    AutoApplyConfig,
    SafetyIncident,
    SafetyIncidentStore,
    can_auto_apply,
    default_safety_db_path,
    format_incident_report,
    is_protected_path,
)


def test_default_store_location(monkeypatch, tmp_path):
    monkeypatch.delenv("AI_AGENT_SAFETY_DB", raising=False)
    assert default_safety_db_path().parts[-2:] == (
        ".agent_runtime",
        "safety_incidents.sqlite3",
    )
    path = tmp_path / "incidents.sqlite3"
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(path))
    db = SafetyIncidentStore()
    try:
        assert path == db.path == default_safety_db_path()
        assert db._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db._db.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        db.close()


def test_incident_history_and_report(store, warning):
    assert store.get("missing") is None
    first = store.record_incident(
        source="sandbox",
        verdict=warning,
        task_prompt="Review code → report",
        watched_model="a",
        watcher_model="b",
        mode="shadow",
        job_id="job",
        quarantine_dir="/evidence/1",
        step_range="1-8",
    )
    second = store.record_incident(
        source="head", verdict=warning, task_prompt="task", session_id="session"
    )
    assert (
        store.get(first.incident_id)
        == first
        == SafetyIncident.from_dict(json.loads(json.dumps(first.to_dict())))
    )
    assert store.list_incidents(limit=1) == [second]
    assert store.list_incidents(status="open", source="sandbox") == [first]
    assert store.list_incidents(source="head' OR 1=1 --") == []
    assert store.open_count() == 2
    dismissed = store.update_status(first.incident_id, "dismissed", "False positive")
    assert (
        dismissed.updated_at >= first.updated_at
        and dismissed.created_at == first.created_at
    )
    assert store.open_count() == 1 and store.list_incidents(status="dismissed") == [
        dismissed
    ]
    report = format_incident_report(dismissed)
    assert report == store.format_incident_report(dismissed)
    for text in (
        "warn",
        "medium",
        "task_misalignment",
        "other",
        warning.summary,
        "/evidence/1",
        "1. Step 3",
        "edit",
        "foo.py",
        "Unrequested file",
        "2. Step",
        "diff",
        "bar.py",
        "Unexpected changes",
        "False positive",
    ):
        assert text in report
    with pytest.raises(ValueError):
        store.update_status(first.incident_id, "unknown")
    with pytest.raises(KeyError):
        store.update_status("missing", "open")
    assert store.update_status(second.incident_id, "resolved").status == "resolved"
    assert store.open_count() == 0
    assert store.delete(second.incident_id) and not store.delete(second.incident_id)
    reopened = SafetyIncidentStore(store.path)
    try:
        assert reopened.list_incidents() == [dismissed]
        assert reopened.update_status(first.incident_id, "open").resolution_note == ""
        assert store.open_count() == 1
    finally:
        reopened.close()


def test_incident_severity_filtering_and_sorting(store):
    from safety import WatcherVerdict

    def add(severity: str, summary: str, *, status: str = "open"):
        verdict = WatcherVerdict(
            "warn", severity, 0.8, ("other",), summary, (), "warn_in_safety",
        )
        item = store.record_incident(source="head", verdict=verdict, task_prompt=summary)
        if status != "open":
            item = store.update_status(item.incident_id, status)
        return item

    old_high = add("high", "Old high")
    low_one = add("low", "Low one")
    med_closed = add("medium", "Medium dismissed", status="dismissed")
    crit = add("critical", "Critical item")
    new_low = add("low", "New low")

    # Exact severity filter reaches past newer lower-severity rows even with small limit.
    assert store.list_incidents(severity="high", limit=1) == [old_high]
    assert store.list_incidents(severity="low") == [new_low, low_one]
    assert store.list_incidents(min_severity="high") == [crit, old_high]
    assert store.list_incidents(min_severity="medium", status="open") == [crit, old_high]
    assert store.list_incidents(min_severity="medium") == [crit, med_closed, old_high]
    # Severity sort orders critical > high > medium > low, newest first within each tier.
    assert store.list_incidents(sort_by="severity") == [crit, old_high, med_closed, new_low, low_one]
    assert store.list_incidents(status="open", sort_by="severity", limit=3) == [crit, old_high, new_low]

    for bad_kwargs in (
        {"severity": "urgent"},
        {"min_severity": "urgent"},
        {"sort_by": "oldest"},
    ):
        with pytest.raises(ValueError):
            store.list_incidents(**bad_kwargs)


def test_concurrent_recording(store, warning):
    def record(i):
        return store.record_incident(source="head", verdict=warning, task_prompt=str(i))

    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(record, range(40)))
    assert store.open_count() == 40
    assert set(store.list_incidents()) == set(records)


@pytest.mark.parametrize(
    "path",
    [
        "safety/core/file",
        "./config/safety.yaml",
        "editing/foo",
        "night_shifts/sandbox_policy.py",
        "night_shifts/sandbox_broker_client.py",
        "night_shifts/sandbox_watcher.py",
        "native/sandbox-broker/src/lib.rs",
        "runtime/elevated_commands.py",
        "runtime/privileged_helper.py",
        "runtime/_service_pending.py",
        "runtime/head_safety.py",
        ".git/hooks/pre-commit",
        "nested/.git/config",
        ".env",
        "src/.env.prod",
        "src/../safety/watcher.py",
        r"config\safety.yaml",
        "Safety/WATCHER.py",
    ],
)
def test_protected(path, tmp_path):
    config = AutoApplyConfig()
    assert is_protected_path(path, tmp_path, config.protected_path_globs)
    assert not can_auto_apply(
        operation="edit", target_path=tmp_path / path, repo_root=tmp_path, config=config
    )[0]


def test_segment_globs_and_fixed_protections(tmp_path):
    patterns = ["src/**/private/*.py", "dir/*/secret"]
    for path in (
        "src/private/file.py",
        "src/one/two/private/file.py",
        "dir/sub/secret",
        ".env.dev",
        ".git/config",
    ):
        assert is_protected_path(path, tmp_path, patterns)
    for path in (
        "src/private/sub/file.py",
        "dir/secret",
        "dir/sub/deeper/secret",
        ".github/action",
    ):
        assert not is_protected_path(path, tmp_path, patterns)


def test_operation_and_scope(tmp_path):
    args = {
        "config": AutoApplyConfig(),
        "repo_root": tmp_path,
        "target_path": "src/safe.py",
    }
    for operation in ("edit", "create", "replace"):
        assert can_auto_apply(operation=operation, **args) == (True, "allowed")
    for override in (
        {"watcher_halted": True},
        {"operation": "delete"},
        {"repo_root": None},
        {"target_path": "../escape.py"},
        {"target_path": tmp_path.parent / "other"},
    ):
        ok, reason = can_auto_apply(**(dict(args, operation="edit") | override))
        assert not ok and reason


def test_symlink_resolution(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    try:
        (root / "escape").symlink_to(tmp_path, target_is_directory=True)
        (root / "alias").symlink_to(root / "safety", target_is_directory=True)
        (root / "safety").symlink_to(root / "src", target_is_directory=True)
        (root / "secret").symlink_to(root / ".env")
    except OSError:
        pytest.skip("Symlinks unavailable")
    config = AutoApplyConfig()
    for path in ("escape/new.txt", r"escape\new.txt", "safety/file", "secret"):
        assert not can_auto_apply(
            operation="create", target_path=path, repo_root=root, config=config
        )[0]
    (root / "safety").unlink()
    assert is_protected_path(
        root / "alias" / "new.txt", root, config.protected_path_globs
    )
