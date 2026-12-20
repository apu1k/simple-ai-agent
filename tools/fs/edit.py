"""Propose head file changes, retaining manual review unless explicitly allowed."""

import json
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from editing.model import FileEdit, PendingEdit
from runtime.state import current_agent_profile
from tools._base import tool
from tools.fs._shared import parse_bool, resolve_write_path


def _should_include_diff(state, requested: bool) -> bool:
    setting = getattr(getattr(state, "model_settings", None), "include_diff", False)
    if setting is True:
        return True
    if setting == "model":
        try:
            return parse_bool(requested, default=False)
        except ValueError:
            return False
    return False


def _proposal_result(
    state, path: str, edit: PendingEdit, operation: str, diff: str, include_diff: bool,
) -> str:
    verb = "create" if operation == "create" else "apply"
    # replace(create_if_missing=True) is actually a create when the file was
    # absent. Evaluate that operation but retain the original approval hint.
    if edit.kind == "create":
        operation = "create"
    label = {"edit": "edit", "replace": "file replacement", "create": "file creation"}[operation]
    parts = [f"Pending {label} #{edit.id} created for {edit.path}."]
    instruction = f"Run \\approve {edit.id} to {verb} or \\reject {edit.id} to discard."
    controller = getattr(state, "head_safety", None)
    if controller is not None and current_agent_profile.get() == "head" and controller.auto_apply_mode != "off":
        # resolve_path follows links. Keep the original name for policy too,
        # otherwise e.g. a protected symlink to an ordinary file loses its name.
        requested = state.cwd / Path(path).expanduser()
        paths = [str(requested)]
        if requested != edit.path:
            paths.append(str(edit.path))
        guard = getattr(state, "auto_apply_context", None)
        approve_edit = partial(state.edit_store.approve, installation_root=getattr(state, "installation_root", None))
        try:
            with guard() if guard else nullcontext(approve_edit) as approve:
                decision = controller.evaluate_auto_apply(operation, paths, diff_bytes=len(diff.encode("utf-8")))
                if decision.allowed:
                    result = approve(edit.id)
                    parts = [f"Auto-applied ({decision.reason}): {result}"]
                    instruction = ""
                else:
                    parts.append(f"Manual review required: {decision.reason}.")
        except (KeyError, ValueError, OSError) as error:
            # The normal approval path owns conflicts and durable unknown outcomes.
            return f"Error: Auto-apply failed for #{edit.id} (status: {edit.status}): {error}"
    if _should_include_diff(state, include_diff):
        parts.append(f"Diff:\n{diff}")
    if instruction:
        parts.append(instruction)
    return "\n\n".join(parts)


@tool(
    description=(
        "Propose exact-match file edits without directly modifying the file. "
        "The edit becomes pending until the user approves it with \\approve <id>. "
        "Separate proposals may target the same file: at approval, non-overlapping "
        "exact replacements are replayed on the latest content. A proposal is rejected "
        "if its changes overlap newer changes, or if a find block is missing or no "
        "longer unique."
    ),
    params={
        "path": "Path to the file to edit.",
        "edits": {
            "type": "array",
            "description": (
                "List of edits. Each edit must have 'find' and 'replace' string fields."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "find": {"type": "string"},
                    "replace": {"type": "string"},
                },
                "required": ["find", "replace"],
                "additionalProperties": False,
            },
        },
        "include_diff": {
            "type": "boolean",
            "description": (
                "Request the generated diff in the result. Defaults to false and is "
                "honored only when the runtime include-diff setting is 'model choice'."
            ),
            "default": False,
        },
    },
    requires_state=True,
    example={
        "action": "propose_file_edit",
        "input": {
            "path": "main.py",
            "edits": [{"find": "print('hello')", "replace": "print('hello world')"}],
        },
    },
)
def propose_file_edit(
    state,
    path: str,
    edits: list,
    include_diff: bool = False,
) -> str:
    if isinstance(edits, str):
        s = edits.strip()
        if not s:
            return "Error: 'edits' must be a non-empty list of edit objects."
        try:
            edits = json.loads(s)
        except (ValueError, RecursionError) as e:
            return f"Error: 'edits' must be a list of edit objects (invalid JSON string): {e}"

    if isinstance(edits, dict):
        edits = [edits]

    if not isinstance(edits, list):
        return "Error: 'edits' must be a list of edit objects."

    if not edits:
        return "Error: 'edits' list is empty. Must provide at least one edit."

    try:
        resolved_path = resolve_write_path(state, path)
    except ValueError as e:
        return f"Error: {e}"

    if not resolved_path.exists():
        return f"Error: File does not exist: {resolved_path}"

    if not resolved_path.is_file():
        return f"Error: Path is not a file: {resolved_path}"

    # Validate and parse edits before touching anything
    parsed_edits = []
    for i, raw_edit in enumerate(edits):
        if not isinstance(raw_edit, dict):
            return f"Error: Edit #{i + 1} must be an object with 'find' and 'replace' keys."

        find = raw_edit.get("find")
        replace = raw_edit.get("replace")

        if not isinstance(find, str):
            return f"Error: Edit #{i + 1} 'find' must be a string."
        if not isinstance(replace, str):
            return f"Error: Edit #{i + 1} 'replace' must be a string."
        if not find:
            return (
                f"Error: Edit #{i + 1} 'find' cannot be empty. "
                "Use propose_file_replace to replace the entire file, including empty files."
            )

        parsed_edits.append(FileEdit(find=find, replace=replace))

    try:
        pending_edit, diff = state.edit_store.propose(resolved_path, parsed_edits)
    except ValueError as e:
        return f"Error: {e}"
    except Exception as e:  # noqa: BLE001 - tool boundary includes persistence failures
        return f"Error: Failed to propose edit: {e}"

    return _proposal_result(state, path, pending_edit, "edit", diff, include_diff)


@tool(
    description=(
        "Propose replacing the entire content of a file without directly modifying it. "
        "This is useful for empty files, notes, generated files, or complete rewrites. "
        "The replacement is added to pending edits and must be approved with \\approve <id>."
    ),
    params={
        "path": "Path to the file whose complete content should be replaced.",
        "content": "The new complete UTF-8 content for the file.",
        "create_if_missing": {
            "type": "boolean",
            "description": "If true, propose creating the file when it does not exist.",
            "default": False,
        },
        "include_diff": {
            "type": "boolean",
            "description": (
                "Request the generated diff in the result. Defaults to false and is "
                "honored only when the runtime include-diff setting is 'model choice'."
            ),
            "default": False,
        },
    },
    requires_state=True,
    example={
        "action": "propose_file_replace",
        "input": {
            "path": "notes.md",
            "content": "Hello, these are my notes:\n1. make more\n",
            "create_if_missing": False,
        },
    },
)
def propose_file_replace(
    state,
    path: str,
    content: str = "",
    create_if_missing: bool = False,
    include_diff: bool = False,
) -> str:
    try:
        resolved_path = resolve_write_path(state, path)
    except ValueError as e:
        return f"Error: {e}"

    if content is None:
        content = ""

    if not isinstance(content, str):
        return "Error: 'content' must be a string."

    try:
        should_create = parse_bool(create_if_missing, default=False)
    except ValueError as e:
        return f"Error: {e}"

    try:
        pending_edit, diff = state.edit_store.propose_replace(
            resolved_path,
            content,
            create_if_missing=should_create,
        )
    except ValueError as e:
        return f"Error: {e}"
    except UnicodeDecodeError:
        return f"Error: File is not valid UTF-8: {resolved_path}"
    except PermissionError:
        return f"Error: Permission denied: {resolved_path}"
    except Exception as e:  # noqa: BLE001 - tool boundary includes persistence failures
        return f"Error: Failed to propose file replacement: {e}"

    return _proposal_result(state, path, pending_edit, "replace", diff, include_diff)


@tool(
    description=(
        "Propose creating a new file without writing it immediately. "
        "The creation is added to pending edits and must be approved with \\approve <id>."
    ),
    params={
        "path": "Path of the file to create.",
        "content": "Initial UTF-8 content for the new file.",
        "include_diff": {
            "type": "boolean",
            "description": (
                "Request the generated diff in the result. Defaults to false and is "
                "honored only when the runtime include-diff setting is 'model choice'."
            ),
            "default": False,
        },
    },
    requires_state=True,
)
def create_file(
    state,
    path: str,
    content: str = "",
    include_diff: bool = False,
) -> str:
    try:
        resolved_path = resolve_write_path(state, path)
    except ValueError as e:
        return f"Error: {e}"

    if resolved_path.exists():
        return f"Error: File already exists: {resolved_path}"

    try:
        pending_edit, diff = state.edit_store.propose_create(resolved_path, content)
    except ValueError as e:
        return f"Error: {e}"
    except Exception as e:  # noqa: BLE001 - tool boundary includes persistence failures
        return f"Error: Failed to propose file creation: {e}"

    return _proposal_result(state, path, pending_edit, "create", diff, include_diff)
