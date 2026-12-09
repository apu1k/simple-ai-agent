"""
tests/tools/fs/test_search.py

Tests for tools/fs/search.py: find_files, search_text.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pytest

from editing.store import EditStore
from tools.fs import search
from tools.fs._shared import IGNORED_DIRS, MAX_FILE_SIZE_BYTES
from tools.fs.search import find_files, search_text


@dataclass
class FakeState:
    cwd: Path
    edit_store: EditStore | None = None

    def __post_init__(self):
        if self.edit_store is None:
            self.edit_store = EditStore()


def make_state(tmp_path):
    return FakeState(cwd=tmp_path)


# ---------------------------------------------------------------------------
# find_files
# ---------------------------------------------------------------------------

def test_find_files_finds_matching_skips_ignored(tmp_path):
    state = make_state(tmp_path)
    (tmp_path / "keep.py").write_text("x", encoding="utf-8")
    pycache = tmp_path / "__pycache__"
    pycache.mkdir()
    (pycache / "ignored.py").write_text("x", encoding="utf-8")

    result = find_files(state, "*.py", path=".", max_results=100)

    assert "Found 1 file(s)" in result
    assert "keep.py" in result
    assert "ignored.py" not in result


def test_find_files_no_results(tmp_path):
    result = find_files(make_state(tmp_path), "*.go", path=".")
    assert "No files found" in result


def test_find_files_skips_site_packages_dir(tmp_path):
    state = make_state(tmp_path)
    (tmp_path / "keep.py").write_text("x", encoding="utf-8")
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    (site_packages / "ignored.py").write_text("x", encoding="utf-8")

    result = find_files(state, "*.py", path=".", max_results=100)

    assert "keep.py" in result
    assert "ignored.py" not in result


# ---------------------------------------------------------------------------
# search_text
# ---------------------------------------------------------------------------

def test_search_text_finds_matches(tmp_path):
    state = make_state(tmp_path)
    (tmp_path / "example.py").write_text(
        "alpha\nneedle here\nomega\n", encoding="utf-8"
    )

    result = search_text(state, "needle", path=".", file_pattern="*.py")

    assert "Found 1 text match(es)" in result
    assert "example.py:2: needle here" in result


def test_search_text_skips_ignored_dirs(tmp_path):
    state = make_state(tmp_path)
    venv = tmp_path / ".venv"
    venv.mkdir()
    (venv / "ignored.py").write_text("needle\n", encoding="utf-8")

    result = search_text(state, "needle", path=".", file_pattern="*.py")

    assert "No text matches found" in result


def test_search_text_skips_site_packages_dir(tmp_path):
    state = make_state(tmp_path)
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    (site_packages / "ignored.py").write_text("needle\n", encoding="utf-8")

    result = search_text(state, "needle", path=".", file_pattern="*.py")

    assert "No text matches found" in result


@pytest.mark.parametrize("use_find", [True, False])
def test_walk_prunes_ignored_directories_and_sorts_entries(tmp_path, monkeypatch, use_find):
    state = make_state(tmp_path)
    for directory in ("z_dir", "a_dir", ".git", ".venv", "node_modules", "__pycache__"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "nested.txt").write_text("needle", encoding="utf-8")
    for name in ("z.txt", "a.txt"):
        (tmp_path / name).write_text("needle", encoding="utf-8")

    real_walk = os.walk
    visited = []

    def recording_walk(root, *, topdown, followlinks):
        assert topdown is True
        assert followlinks is False
        for item in real_walk(root, topdown=topdown, followlinks=followlinks):
            visited.append(Path(item[0]))
            yield item

    monkeypatch.setattr(search.os, "walk", recording_walk)
    monkeypatch.setattr(search.shutil, "which", lambda _: None)
    if use_find:
        output = find_files(state, "*.txt").splitlines()[2:]
    else:
        output = [line.removesuffix(":1: needle") for line in search_text(state, "needle").splitlines()[2:]]

    assert visited == [tmp_path, tmp_path / "a_dir", tmp_path / "z_dir"]
    assert output == [str(tmp_path / name) for name in (
        "a.txt", "z.txt", "a_dir/nested.txt", "z_dir/nested.txt",
    )]


def test_find_files_accepts_recursive_path_patterns(tmp_path):
    folder = tmp_path / "outer" / "mid" / "inner"
    folder.mkdir(parents=True)
    (folder / "keep.py").touch()
    (tmp_path / "outer" / "no.py").touch()

    result = find_files(make_state(tmp_path), "outer/**/inner/*.py")
    assert result.splitlines()[2:] == [str(folder / "keep.py")]


def test_search_text_regex_and_case_insensitive_literal(tmp_path, monkeypatch):
    monkeypatch.setattr(search.shutil, "which", lambda _: None)
    state = make_state(tmp_path)
    (tmp_path / "example.txt").write_text("ALpha.\nalpha42\nAlpha73\n", encoding="utf-8")

    result = search_text(state, "^alpha[0-9]+$", regex="true", case_sensitive="false")
    assert result.splitlines()[2:] == [
        f"{tmp_path / 'example.txt'}:2: alpha42",
        f"{tmp_path / 'example.txt'}:3: Alpha73",
    ]
    result = search_text(state, "alpha.", regex="false", case_sensitive="false")
    assert result.splitlines()[2:] == [f"{tmp_path / 'example.txt'}:1: ALpha."]
    assert search_text(state, "alpha.", regex="false", case_sensitive="true").startswith("No text matches")


def test_search_text_invalid_regex(tmp_path):
    result = search_text(make_state(tmp_path), "[", regex=True)
    assert result.startswith("Error: Invalid regular expression:")


@pytest.mark.parametrize("value", [-1, 6, 1.5, "no", False])
def test_search_text_rejects_invalid_context(tmp_path, value):
    assert search_text(make_state(tmp_path), "a", context_lines=value) == (
        "Error: context_lines must be an integer from 0 to 5."
    )


def test_search_text_context_merges_overlaps_and_counts_only_matches(tmp_path, monkeypatch):
    def unexpected_which(_):
        pytest.fail("Searches with context must use Python")

    monkeypatch.setattr(search.shutil, "which", unexpected_which)
    file_path = tmp_path / "example.txt"
    file_path.write_text("needle one\nshared context\nneedle two\nafter\nneedle three\n", encoding="utf-8")

    output = search_text(make_state(tmp_path), "needle", context_lines=1, max_results=2)

    assert output.startswith("Found 2 text match(es)")
    assert output.splitlines()[2:] == [
        f"{file_path}:1: needle one",
        f"{file_path}:2- shared context",
        f"{file_path}:3: needle two",
        f"{file_path}:4- after",
        "",
        "Result limit reached: 2",
    ]


@pytest.mark.parametrize("regex,case_sensitive,query", [
    (False, False, "-needle"),
    (True, True, "-needle(s)?"),
])
def test_search_text_rg_candidate_filter_preserves_python_output(
    tmp_path, monkeypatch, regex, case_sensitive, query,
):
    first = tmp_path / "z.txt"
    second = tmp_path / "nested" / "a.txt"
    second.parent.mkdir()
    first.write_text("-needle  \n\n-needle\n", encoding="utf-8")
    second.write_text("-needle last\n", encoding="utf-8")
    (tmp_path / "exclude.py").write_text("-needle\n", encoding="utf-8")
    (tmp_path / "unmatched.txt").write_text("haystack\n", encoding="utf-8")
    ignored = tmp_path / ".venv"
    ignored.mkdir()
    (ignored / "exclude.txt").write_text("-needle\n", encoding="utf-8")
    (tmp_path / "too_large.txt").write_bytes(b"-needle\n" + b" " * MAX_FILE_SIZE_BYTES)

    state = make_state(tmp_path)
    monkeypatch.setattr(search.shutil, "which", lambda _: None)
    expected = search_text(state, query, file_pattern="*.txt", regex=regex, case_sensitive=case_sensitive)
    monkeypatch.setattr(search.shutil, "which", lambda command: command)

    def fake_run(argv, *, shell, timeout, **kwargs):
        assert shell is False
        assert 0 < timeout <= 5
        command, paths = argv[:argv.index("--")], argv[argv.index("--") + 1:]
        assert paths == [query, str(tmp_path / "unmatched.txt"), str(first), str(second)]
        assert command[0] == "rg"
        assert {"--no-heading", "--line-number", "--with-filename", "--color=never"} <= set(command)
        assert ("--fixed-strings" in command) is not regex
        assert ("--ignore-case" in command) is not case_sensitive
        assert command[command.index("--max-filesize") + 1] == str(MAX_FILE_SIZE_BYTES)
        globs = {value for flag, value in pairwise(command) if flag == "--glob"}
        assert globs == {"*.txt", *(f"!{name}" for name in IGNORED_DIRS)}
        return subprocess.CompletedProcess(argv, 0, bytes(second) + b"\0" + bytes(first) + b"\0", b"")

    monkeypatch.setattr(search.subprocess, "run", fake_run)
    called = []
    real_scan = search._scan_file

    def record_scan(path, *args):
        called.append(path)
        return real_scan(path, *args)

    monkeypatch.setattr(search, "_scan_file", record_scan)
    assert search_text(state, query, file_pattern="*.txt", regex=regex, case_sensitive=case_sensitive) == expected
    assert called == [first, second]


@pytest.mark.parametrize("exit_code", [None, 2, 1])
def test_search_text_rg_failure_falls_back_but_exit_one_does_not(tmp_path, monkeypatch, exit_code):
    calls = []
    (tmp_path / "test.txt").write_text("needle\n", encoding="utf-8")
    monkeypatch.setattr(search.shutil, "which", lambda command: command)

    def fake_run(argv, *, timeout, **kwargs):
        calls.append(argv)
        if exit_code is None:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, exit_code, b"", b"")

    monkeypatch.setattr(search.subprocess, "run", fake_run)
    result = search_text(make_state(tmp_path), "needle")
    assert len(calls) == 1
    if exit_code == 1:
        assert result.startswith("No text matches")
    else:
        assert f"{tmp_path / 'test.txt'}:1: needle" in result


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep not installed")
def test_search_text_real_rg_and_python_agree(tmp_path, monkeypatch):
    (tmp_path / ".gitignore").write_text("hidden.txt\n", encoding="utf-8")
    (tmp_path / "hidden.txt").write_bytes(b"-NEEDLE\r\nanother -needle")
    (tmp_path / ".example.txt").write_text("-needle again", encoding="utf-8")
    state = make_state(tmp_path)
    original_scan = search._scan_file

    def check_candidates(path, *args):
        assert path.name != ".gitignore"  # Must not use the Python-only path.
        return original_scan(path, *args)

    with monkeypatch.context() as patches:
        patches.setattr(search, "_scan_file", check_candidates)
        accelerated = search_text(state, "-needle", case_sensitive=False)
    monkeypatch.setattr(search.shutil, "which", lambda _: None)
    assert search_text(state, "-needle", case_sensitive=False) == accelerated
