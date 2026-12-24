"""
conftest.py

Ensures the project root is on sys.path so that all packages
(core, tools, editing, llm, io, runtime, config) are importable
during pytest runs without needing `pip install -e .`.
"""

import os
import sys
from pathlib import Path

import pytest

# Project root = the directory containing this file
PROJECT_ROOT = Path(__file__).parent.resolve()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.secret_env import scrub_environment

# Remove inherited credentials before test modules or fixtures can use them.
# Tests can still opt in to dummy credentials after collection starts.
for name in os.environ.keys() - scrub_environment(os.environ).keys():
    os.environ.pop(name, None)

# Tests must not inherit Textual Serve's development environment. Otherwise
# importing Textual connects pytest to devtools and recreates textual.log.
os.environ.pop("TEXTUAL", None)
os.environ.pop("TEXTUAL_LOG", None)
# config.settings is imported during collection. Do not load the checkout's .env.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

# Providers are loaded during collection and in subprocess fixtures.
os.environ["AI_AGENT_PROVIDERS_FILE"] = str(PROJECT_ROOT / "tests" / "providers.offline.toml")

pytest_plugins = ("tests._git_fixtures",)


@pytest.fixture(autouse=True)
def isolate_host_state(tmp_path, monkeypatch):
    """Keep implicit runtime state in scratch space, including in child processes."""
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(tmp_path / "sandbox_queue.sqlite3"))
    monkeypatch.setenv("AI_AGENT_SANDBOX_RUNS_ROOT", str(tmp_path / "sandbox_runs"))
    monkeypatch.setenv("AI_AGENT_SANDBOX_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("AI_AGENT_SANDBOX_AUTO_START_RUNNER", "0")
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    # Real Git commands on scratch repos must not inherit signing or hook settings.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "absent.gitconfig"))
    # A pytest process started from a Git hook can inherit a real repo/index.
    for name in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_TEMPLATE_DIR",
        "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def offline_sandbox_broker(tmp_path, monkeypatch):
    """Resolve installed-broker probes against an empty fixture directory."""
    from night_shifts import sandbox_broker_client

    monkeypatch.setattr(sandbox_broker_client, "_program_files", lambda: tmp_path / "program-files")
