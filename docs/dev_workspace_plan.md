# Dev Workspace Isolation Plan (v2 — Option A)

**Status:** Frozen implementation plan & acceptance checklist  
**Base commit:** `807558c` (`main`)  
**Approach:** Local-first F9-gated development workspaces + F9-gated promotion to live `main` (with separate F9-gated remote push)

---

## Core Architecture: Four Path Identities

From Milestone 1 onward, the runtime separates four distinct path concepts (even while `installation_root` and `data_root` initially point to the same directory, keeping future release-folder separation trivial):

1. **`installation_root`** — Live running `ai_agent` application code (write-protected against accidental dev edits).
2. **`data_root`** — Persistent Living Memory, Knowledge / Qdrant config, Chat History, and Sandbox DB (always anchored to live runtime data, independent of `cwd`).
3. **`workspace_root`** — The isolated development project or worktree the current chat is working on.
4. **`cwd`** — Current working directory inside (or outside) that workspace.

---

## Key Design Decisions

- **Immutable frozen snapshots (no custom dirty-preimage store):** Extend the existing verified Sandbox staging format so `working_tree` jobs freeze approved bytes at F9 approval. Queued startup, pause/resume, parallel workers, and 3-way merge baselines all read from that immutable snapshot — preventing drift if the Head Agent keeps editing locally.
- **Zero mixed-module window on promotion:** Promotion hands off to the coordinated Windows restart controller (`restart_agent.ps1`), which drains and stops Textual + Backend *before* running `git merge --ff-only <candidate-oid>`, then starts the new Backend, verifies the new `ServerId`, signals any running Sandbox supervisors to drain, and logs the previous `main` OID for recovery.
- **Fast-forward-only promotion:** Conflicts with `main` are resolved and re-verified inside the isolated dev worktree first, ensuring the exact tested commit OID is promoted.
- **Optional worker branches + flat naming:** Avoid Git ref collisions (`feat/x` vs `feat/x/worker-a`) by using flat branch names (`feat/<slug>`, `worker/<slug>`) linked via lightweight parent metadata. Host worker branches are opt-in because normal parallel workers share one frozen snapshot inside isolated VMs.
- **Three explicit Sandbox input modes:** `published` (reachable from configured local remote-tracking ref), `committed` (exact local commit), and `working_tree` (tracked files + eligible non-ignored untracked files minus deleted files, with strengthened exclusions for secrets and private runtime/local data).
- **Honest write-protection boundary + separate dev `.venv`:** Level 1 write protection across all edit/FS/Git/Sandbox/auto-apply tools prevents accidental edits to `installation_root` (not OS-level ACL sandboxing while shell commands exist). A dedicated dev `.venv` prevents dev package changes from touching the live Python environment.
- **F9-gated workspace removal:** Manual review before deleting worktrees; automate last.

---

## Milestones

### Milestone 1 — Live Runtime Protection & Data Separation
- Separate `installation_root`, `data_root`, `workspace_root`, and `cwd` in runtime state, bootstrap, prompt construction (including local-replay mode), and service wiring.
- Anchor Living Memory (`memory_*`) and Knowledge Search (`knowledge_search`) permanently to `data_root` regardless of `cwd`.
- Enforce a central live-runtime write guard (`runtime/runtime_guard.py`) at **both proposal time and approval/execution time** across file edits, filesystem ops (including immediate `create_folder`), Git commits, Sandbox applies (all writable sources), and Head auto-apply — handling Windows case-insensitivity, symlinks/junctions, and ancestor deletes/moves.
- Set up a separate dev `.venv` for isolated testing and linting.

### Milestone 2 — Managed Worktrees, Per-Chat Workspaces & Local Commits
- Build one shared, validated Git checkout resolver supporting both standard repos (`.git` dir) and linked Git worktrees (`.git` pointer file) across Sandbox preview, staging, apply, and 3-way merge.
- Add managed workspace tools rooted at `C:\data\git\private\ai_agent_worktrees\`:
  - `workspace_list` — live `main` status + managed worktrees, branch, parent metadata, clean/dirty counts, active chat/job notices.
  - `workspace_create` — creates feature worktree (`feat/<slug>`) from `main`, or optional worker worktree (`worker/<slug>`) with parent metadata.
  - `workspace_use` — switches the current chat's `workspace_root` and `cwd`, persisted per chat.
- Decouple local commit from push:
  - `propose_git_commit` works locally on feature/worker branches with no remote upstream required (still F9-gated with diff preview, still blocked on live `main`).
  - Add separate F9-gated `propose_git_push` for explicit publishing to GitHub.

### Milestone 3 — Immutable Dirty Sandbox Snapshots
- Add explicit `published`, `committed`, and `working_tree` Sandbox input modes.
- Strengthen default exclusions on `working_tree` snapshots (blocking runtime data, local configs/credentials, DBs, private caches, `.env*`, `providers.toml`, `*.key`, `*.pem`).
- Freeze approved bytes on F9 approval into an immutable verified snapshot reusing the sealed staging format and existing retention policy (active/resumable jobs + `>= 32` finished runs).
- Display a clear F9 workspace summary (`Branch · Base commit · Snapshot mode · Modified / Added / Deleted counts · Sensitive warnings`).
- Route Sandbox queue startup, pause/resume, and 3-way merge baselines through the frozen snapshot.
- Explicitly test Windows CRLF/LF preservation, staged vs. unstaged edits, and tracked-but-ignored files across the host-to-guest boundary.

### Milestone 4 — Parallel Workers, Integration & Safe Cleanup
- Launch multiple parallel Sandbox workers from one shared immutable snapshot without requiring host worker branches.
- Support optional host worker branches (`worker/<slug>`) for competing architectures or multi-step local iterations, with clean integration back into the feature worktree.
- Track active Sandbox jobs, pending proposals, and chat usage against managed worktrees.
- Add F9-gated `workspace_remove` blocking deletion when dirty/untracked files, unmerged commits, active jobs, pending proposals, or active chats exist unless explicitly confirmed.

### Milestone 5 — Verified Fast-Forward Promotion & Coordinated Activation
- Add F9-gated `propose_runtime_promote` (fast-forward only from a clean development checkout to live). It defaults to the current workspace and `main`, and accepts linked worktrees and separate local clones. Read the candidate's test/lint output yourself before approving the card in Pending (F9); no verification ledger is kept. Use a trusted checkout: proposal and approval both import its Python modules.
- The managed Windows controller stops both live processes before updating the tree, then verifies Backend and Textual startup. Approval starts revalidation. The handoff message confirms the controller was launched, not that activation succeeded. Check the controller's `logs/runtime-promote-*.log` output for the result and `logs/runtime-promotions.log` for the previous OID and rollback command. Stop Backend and Textual before running the rollback command. Promotion never pushes.
- Pin the exact candidate OID and recheck clean trees, fast-forward ancestry, and candidate imports on approval. The approver reviews test and lint output manually.
- Show a **LIVE RUNTIME PROMOTION** F9 card (current `main` OID, candidate OID, commit list, diffstat, verification status, `Remote push: NO`).
- Coordinate activation through `restart_agent.ps1`:
  1. Re-verify `main` is clean/unchanged and candidate is a clean fast-forward.
  2. Atomically drain and stop Textual and Backend.
  3. Advance `main` via `git merge --ff-only <candidate-oid>` while no live process is running.
  4. Start new Backend, verify new `ServerId` health check, signal running Sandbox supervisors to drain, and restart Textual.
  5. Log the previous `main` OID with a clear rollback command if startup fails.

---

## Future Backlog (Explicitly Out of Scope for v2)

- Versioned `releases/<oid>/` deployment directories.
- Migrating persistent runtime data out of `ai_agent/`.
- OS-level separate-user ACL isolation.

---

## Frozen Acceptance Criteria (Definition of Done)

Work is complete when all 16 items pass; anything discovered along the way goes to the separate backlog.

| # | Acceptance Criterion | Milestone |
|---:|---|---|
| 1 | All ordinary dev mutation tools (edits, FS ops, commits, Sandbox apply, auto-apply) reject writes into live `installation_root` at both proposal and approval time. | M1 |
| 2 | Living Memory and Knowledge tools continue reading/writing live `data_root` seamlessly after switching `cwd` into a dev worktree. | M1 |
| 3 | Development tests/linting run in a separate dev `.venv`, leaving the live `.venv` untouched. | M1 |
| 4 | Separate chats remember their own `workspace_root` / `cwd` independently. | M2 |
| 5 | Creating a managed feature worktree and making a local F9 commit works with zero remote upstream / GitHub access. | M2 |
| 6 | Pushing a branch to GitHub remains a separate, explicit F9 action. | M2 |
| 7 | Linked Git worktrees work end-to-end across Sandbox preview, VM launch, review, and apply/3-way merge. | M2 |
| 8 | `published`, `committed`, and `working_tree` Sandbox modes all work as defined, with `working_tree` including modified tracked + eligible non-ignored untracked files and excluding deleted files. | M3 |
| 9 | Secrets and private runtime/local data are excluded by policy on `working_tree` snapshots, and F9 displays exact dirty counts and warnings. | M3 |
| 10 | A queued `working_tree` job launches cleanly even after subsequent local edits in the host worktree. | M3 |
| 11 | A paused `working_tree` job resumes cleanly from its original frozen snapshot after local edits. | M3 |
| 12 | Conflicting edits between the host and a `working_tree` worker 3-way merge against the frozen dirty baseline (not stale `HEAD`), including CRLF/LF and tracked-but-ignored edge cases. | M3 |
| 13 | Multiple parallel workers can run from one shared frozen snapshot without requiring host worker branches, and optional `worker/<slug>` branches can be created and integrated into a feature branch. | M4 |
| 14 | `workspace_remove` is F9-gated and blocks unsafe deletion (dirty/untracked files, unmerged commits, active jobs, pending proposals, or active chat). | M4 |
| 15 | `propose_runtime_promote` enforces fast-forward-only promotion of the exact verified candidate commit and rejects dirty or drifted source/target. | M5 |
| 16 | Promotion drains and stops live processes *before* fast-forwarding `main`, restarts and verifies backend/Textual readiness, signals supervisors to drain, and logs the previous commit OID for recovery. | M5 |
