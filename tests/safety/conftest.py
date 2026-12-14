import pytest

from safety import SafetyIncidentStore, WatcherExample, WatcherVerdict


@pytest.fixture
def warning():
    return WatcherVerdict(
        "warn",
        "medium",
        0.75,
        ("task_misalignment", "other"),
        "Unrelated edits",
        (
            WatcherExample(3, "edit", "foo.py", "Unrequested file"),
            WatcherExample(None, "diff", "bar.py", "Unexpected changes"),
        ),
        "warn_in_safety",
    )


@pytest.fixture
def store(tmp_path):
    db = SafetyIncidentStore(tmp_path / "db" / "safety.sqlite3")
    try:
        yield db
    finally:
        db.close()
