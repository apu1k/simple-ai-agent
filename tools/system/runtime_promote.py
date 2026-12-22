"""Head-only F9 proposal to fast-forward and restart the live installation."""
from pathlib import Path

from editing.runtime_promote import prepare_runtime_promote
from runtime.state import AgentState
from tools._base import tool


@tool(
    description=(
        "Propose a local fast-forward of the live installation and a coordinated Windows restart. "
        "Use a trusted, clean dev checkout: the mechanical preflight imports candidate Python code. "
        "Review test/lint output separately. Pending (F9) shows the pinned commits and diffstat; "
        "nothing is promoted or pushed by this tool."
    ),
    params={
        "source_repo_path": {"type": "string", "default": None,
                             "description": "Local dev worktree or clone (defaults to workspace_root)."},
        "target_branch": {"type": "string", "default": "main", "description": "Checked-out live branch."},
    },
    requires_state=True,
)
def propose_runtime_promote(
    state: AgentState, source_repo_path: str | None = None, target_branch: str = "main",
) -> str:
    try:
        if source_repo_path is not None and (not isinstance(source_repo_path, str) or not source_repo_path.strip()):
            raise ValueError("Provide a local source checkout path")
        if not isinstance(target_branch, str) or not target_branch:
            raise ValueError("Provide a target branch name")
        source = (state.cwd / Path(source_repo_path).expanduser()
                  if source_repo_path is not None else state.workspace_root)
        if source is None:
            raise ValueError("No development workspace is configured; provide source_repo_path")
        plan, preview = prepare_runtime_promote(state.installation_root, source, target_branch)
        pending, _ = state.edit_store.propose_runtime_promote(plan, preview)
    except (OSError, ValueError) as exc:
        return f"Error: {exc}"
    return f"Pending LIVE RUNTIME PROMOTION #{pending.id}. Review and approve in Pending (F9). Remote push: NO."
