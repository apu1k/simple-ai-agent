"""Head-only explicit Git push proposals."""
from pathlib import Path

from editing.git_push import prepare_push
from tools._base import tool


@tool(
    description=(
        'Propose pushing the current local commit to a named Git remote and branch. '
        'Pending (F9) shows the exact commit, destination and a summary based on local tracking information. '
        'Approval pushes only the reviewed commit and never force-pushes. No network request is made '
        'until approval. Commit any intended changes locally before proposing a push.'
    ),
    params={
        'repo_path': 'Git worktree directory (or a subdirectory), absolute or relative to the agent working directory.',
        'remote': {
            'type': 'string', 'default': None,
            'description': 'Configured remote name. Defaults to the checked-out branch’s upstream remote.',
        },
        'branch': {
            'type': 'string', 'default': None,
            'description': 'Target branch (short name or refs/heads/...). Defaults to the checked-out branch’s upstream ref.',
        },
    },
    requires_state=True,
)
def propose_git_push(state, repo_path: str, remote: str | None = None, branch: str | None = None) -> str:
    try:
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise ValueError('Provide a Git worktree directory')
        root, plan, preview = prepare_push(
            state.cwd / Path(repo_path).expanduser(), remote, branch,
            installation_root=getattr(state, 'installation_root', None),
        )
        pending, _ = state.edit_store.propose_git_push(root, plan, preview)
    except (OSError, ValueError) as exc:
        return f'Error: {exc}'
    return (f'Pending Git push #{pending.id} for {root}. '
            'Review and accept or reject it in Pending (F9). Nothing has been pushed.')
