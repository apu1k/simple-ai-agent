"""
tools/fs/search.py

Filesystem search tools: find_files, search_text.
"""

import os
import re
import shutil
import subprocess
from collections import deque
from collections.abc import Callable, Iterator
from itertools import islice
from pathlib import Path
from time import monotonic

from tools._base import tool
from tools.fs._shared import (
    IGNORED_DIRS,
    MAX_FILE_SIZE_BYTES,
    parse_bool,
    resolve_path,
    walk_matching_files,
)

_RG_BATCH_SIZE = 128
_RG_TIMEOUT_SECONDS = 5


@tool(
    description="Recursively find files by filename pattern.",
    params={
        "pattern": "Filename pattern, e.g. '*.py', '*.md', 'config*'.",
        "path": {
            "type": "string",
            "description": "Directory to search in.",
            "default": ".",
        },
        "max_results": {
            "type": "integer",
            "description": "Maximum number of results to return.",
            "minimum": 1,
            "default": 100,
        },
    },
    requires_state=True,
    example={"action": "find_files", "input": {"pattern": "*.py", "path": ".", "max_results": 100}},
)
def find_files(state, pattern: str, path=".", max_results=100) -> str:
    search_root = resolve_path(state, path)

    try:
        max_results = int(max_results)

        if not search_root.exists():
            return f"Error: Path does not exist: {search_root}"
        if not search_root.is_dir():
            return f"Error: Path is not a directory: {search_root}"

        matches = []
        for file_path in walk_matching_files(search_root, pattern):
            matches.append(str(file_path))
            if len(matches) >= max_results:
                break

        if not matches:
            return f"No files found for pattern '{pattern}' in {search_root}."

        lines = [f"Found {len(matches)} file(s) for pattern '{pattern}' in {search_root}:", ""]
        lines.extend(matches)
        if len(matches) >= max_results:
            lines += ["", f"Result limit reached: {max_results}"]
        return "\n".join(lines)

    except PermissionError:
        return f"Error: Permission denied while searching in: {search_root}"
    except (OSError, ValueError, TypeError, NotImplementedError, OverflowError) as e:
        return f"Error: Failed to find files in '{search_root}': {e}"


def _parse_context_lines(value: int | str) -> int:
    error = "context_lines must be an integer from 0 to 5."
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            raise ValueError(error) from None
    if type(value) is not int or not 0 <= value <= 5:
        raise ValueError(error)
    return value


def _can_use_rg(query: str, regex: bool, case_sensitive: bool) -> bool:
    # Use rg only where it cannot miss a Python match. The engines differ on
    # Unicode classes, inline flags, anchors/newlines and some case foldings.
    if not query.isascii() or any(char in query for char in "\r\n\0"):
        return False
    if not case_sensitive and "i" in query.lower():  # Python also folds dotted/dotless I
        return False
    return not regex or ("(?" not in query and not any(char in query for char in "\\[]^${}"))


def _small_files(files: Iterator[Path]) -> Iterator[Path]:
    for file_path in files:
        try:
            if file_path.stat().st_size <= MAX_FILE_SIZE_BYTES:
                yield file_path
        except OSError:
            continue


def _rg_candidate_files(
    files: Iterator[Path], query: str, file_pattern: str, regex: bool, case_sensitive: bool,
) -> Iterator[Path]:
    executable = shutil.which("rg")
    if executable is None or not _can_use_rg(query, regex, case_sensitive):
        yield from files
        return

    # Let rg reject non-matching files in bounded batches. Python still owns
    # traversal/order, UTF-8 validation, line numbering and result formatting.
    args = [
        executable, "--no-config", "--no-heading", "--line-number", "--with-filename",
        "--color=never", "--max-filesize", str(MAX_FILE_SIZE_BYTES),
        "--files-with-matches", "--null", "--text", "--encoding=none",
    ]
    if not regex:
        args.append("--fixed-strings")
    if not case_sensitive:
        args.append("--ignore-case")
    if file_pattern != "*":
        # Attach leading-dash patterns so they cannot be interpreted as options.
        args.extend([f"--glob={file_pattern}"] if file_pattern.startswith("-") else ["--glob", file_pattern])
    for ignored in sorted(IGNORED_DIRS):
        args.extend(["--glob", f"!{ignored}"])
    args.extend(["--", query])

    deadline = monotonic() + _RG_TIMEOUT_SECONDS
    while batch := list(islice(files, _RG_BATCH_SIZE)):
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            result = subprocess.run(
                [*args, *map(str, batch)],
                shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                check=False, timeout=remaining,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
        if result.returncode not in (0, 1):
            break
        if result.returncode == 1:
            continue
        records = result.stdout.split(b"\0")
        candidates = {Path(os.fsdecode(record)) for record in records[:-1]}
        if records[-1] or not candidates or not candidates.issubset(batch):
            break  # Unexpected output; don't silently drop matches.
        yield from (file_path for file_path in batch if file_path in candidates)
    else:
        return

    # On failure, replay the current batch and continue with Python only.
    yield from batch
    yield from files


def _scan_file(
    file_path: Path, matches: Callable[[str], bool], limit: int, context: int,
) -> tuple[int, list[str]]:
    count = 0
    output: list[str] = []
    before: deque[tuple[int, str]] = deque(maxlen=context)
    last_shown = 0
    after_until = 0

    with file_path.open("r", encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            if count < limit and matches(line):
                output.extend(
                    f"{file_path}:{previous}- {text.rstrip()}"
                    for previous, text in before if previous > last_shown
                )
                output.append(f"{file_path}:{number}: {line.rstrip()}")
                count += 1
                after_until = number + context
                last_shown = number
            elif number <= after_until:
                output.append(f"{file_path}:{number}- {line.rstrip()}")
                last_shown = number

            if count == limit and number >= after_until:
                break
            before.append((number, line))

    return count, output


@tool(
    description="Recursively search files for literal text or a Python regular expression.",
    params={
        "query": "Text or regular expression to search for.",
        "path": {
            "type": "string",
            "description": "Directory to search in.",
            "default": ".",
        },
        "file_pattern": {
            "type": "string",
            "description": "Filename pattern to limit searched files.",
            "default": "*",
        },
        "max_results": {
            "type": "integer",
            "description": "Maximum number of matches to return.",
            "minimum": 1,
            "default": 100,
        },
        "regex": {
            "type": "boolean", "description": "Interpret query as a Python regex.", "default": False,
        },
        "case_sensitive": {
            "type": "boolean", "description": "Match case exactly.", "default": True,
        },
        "context_lines": {
            "type": "integer", "description": "Lines of context before and after each match.",
            "minimum": 0, "maximum": 5, "default": 0,
        },
    },
    requires_state=True,
    example={
        "action": "search_text",
        "input": {"query": "def parse", "path": ".", "file_pattern": "*.py", "max_results": 100},
    },
)
def search_text(
    state, query: str, path=".", file_pattern="*", max_results=100,
    regex: bool = False, case_sensitive: bool = True, context_lines: int = 0,
) -> str:
    search_root = resolve_path(state, path)

    try:
        max_results = int(max_results)
        regex = parse_bool(regex)
        case_sensitive = parse_bool(case_sensitive, default=True)
        try:
            context_lines = _parse_context_lines(context_lines)
        except ValueError as e:
            return f"Error: {e}"

        if not search_root.exists():
            return f"Error: Path does not exist: {search_root}"
        if not search_root.is_dir():
            return f"Error: Path is not a directory: {search_root}"

        if regex or not case_sensitive:
            try:
                pattern = re.compile(query if regex else re.escape(query), 0 if case_sensitive else re.IGNORECASE)
            except re.error as e:
                return f"Error: Invalid regular expression: {e}"

            def matches(line: str) -> bool:
                return pattern.search(line.removesuffix("\n") if regex else line) is not None
        else:
            def matches(line: str) -> bool:
                return query in line

        files = _small_files(walk_matching_files(search_root, file_pattern))
        if context_lines == 0:
            files = _rg_candidate_files(files, query, file_pattern, regex, case_sensitive)

        count = 0
        output = []
        limit = max(1, max_results)
        for file_path in files:
            try:
                found, lines = _scan_file(file_path, matches, limit - count, context_lines)
            except (UnicodeDecodeError, OSError):
                continue
            count += found
            output.extend(lines)
            if count >= limit:
                break

        if count == 0:
            return (
                f"No text matches found for query '{query}' "
                f"in {search_root} with file pattern '{file_pattern}'."
            )

        header = (
            f"Found {count} text match(es) for query '{query}' "
            f"in {search_root} with file pattern '{file_pattern}':"
        )
        if count >= max_results:
            output += ["", f"Result limit reached: {max_results}"]
        return "\n".join([header, "", *output])

    except PermissionError:
        return f"Error: Permission denied while searching in: {search_root}"
    except (OSError, ValueError, TypeError, NotImplementedError, OverflowError) as e:
        return f"Error: Failed to search text in '{search_root}': {e}"
