# Gate D1: sandbox broker and sequential jobs

The user-facing name is **Sandbox**; the Python package remains `night_shifts`.
Jobs queue in SQLite and start one disposable VM on demand. There is no idle
VM pool. Dependencies are execution order only: `--depends-on <job-id>` waits
for a completed predecessor; a failed or cancelled predecessor cancels its
queued dependents. Output patches are never applied or inherited implicitly.

## What runs where

- The normal Windows user owns preview approval, workspace staging, the queue,
  model calls, and review export. The VM has no connected network and no keys.
  The selected provider can still receive task text and exposed source snippets
  **from the host**. A filename check is not a secret scan.
- The one-time, reviewed `install_sandbox_broker_task.ps1` installs the fixed
  `\AiAgentSandboxBroker` SYSTEM task. It pins `worker-v2.vhdx` by SHA-256; its
  protected code accepts no command strings, arbitrary image paths, or network
  settings. The user can trigger the task and read receipts, not change it.
- The task takes a bounded JSON request and a digest-bound, fixed-name ISO from
  its sibling inbox. It rejects links, copies the held ISO into protected
  staging, and attaches only that copy. SQLite records the action and job
  before Hyper-V work. Reopening a pending request cannot repeat a lifecycle
  side effect. This is not a boundary against a Windows administrator.

Build a bundle unelevated from a reviewed offline x64 CPython 3.14 Windows
embeddable ZIP:

```powershell
python -m night_shifts.sandbox_broker_bundle --python-zip <reviewed-zip> --output <new-bundle.zip>
```

The installer takes `-BundlePath`, the independently reviewed `-BundleSha256`,
`-WorkerImage`, and `-OperatorSid` in a separate approved Administrator step.
It never starts a VM or overwrites an existing install; inspect any incomplete
install rather than rerunning it. Gate D1's offline tests do not verify live
Task Scheduler ACLs, Hyper-V, or `AF_HYPERV` as the operator.

## Running jobs after installation

For a single smoke run without the queue:

```powershell
python -m night_shifts.gate_c_live --fixture --use-broker --provider openai --model gpt-6.2-sol --print-patch
```

For queued runs, first review Gate C's `--profile ... --preview-only` result.
With the same operator-owned profile and the reviewed digest:

```powershell
python -m night_shifts.sandbox_runner enqueue --profile <profile.json> `
  --approve-preview <sha256> --provider <key> --model <model-id> --task-file <task.txt> `
  --work-root <local-work-dir> --review-dir <new-review-dir>
python -m night_shifts.sandbox_runner serve
```

`serve` is a foreground process you can start in a separate terminal or
supervise independently of chat. `run-once` handles at most one job. All
commands accept `--db-path` before the subcommand; use the same database for
`status [--job-id <id>]`, `cancel --job-id <id>`, and the supervisor. The broker
installer does not start a supervisor.

The runner rechecks the exact preview before staging and again through Gate B
when building the ISO. The lease stays live during blocking provider, staging,
and VM work. `cancel` stops queued jobs immediately and active sessions before
the next tool or model request; it cannot interrupt an in-flight synchronous
request. Partial work may be available in the review bundle. A completed model
report is not proof tests passed; inspect the bundle.

An expired lease or missing broker receipt is **not proof that the VM stopped**.
The queue blocks further starts when cleanup is uncertain. After reviewing the
job status, explicitly run `reconcile --job-id <id>` for that exact job. This
checks broker ownership, fences a delayed start for the same job, and only
clears the queue slot after a successful cleanup receipt. This does not delete
other Gate A/B/C VMs. Keep unknown receipts and runner artifacts for diagnosis.

## Gate D2: Sandbox from chat

- `sandbox_preview` previews a committed Git checkout or a multi-source profile.
  It does not stage an ISO, enqueue a job, or contact a provider.
- `propose_sandbox_job` creates an F9 request. Review the snapshot digest,
  exact task, provider/model, resource limits, and any filename warnings.
  **No job is queued until you approve.** Approval rechecks the snapshot; the
  runner checks it again before staging. Do not put credentials in task text.
  Exclude sensitive files; filename checks are not a secret scan. An explicit
  filename override is bound to the reviewed snapshot and shown in F9.
- `sandbox_status` reports progress and cleanup state. `sandbox_cancel` cancels
  a queued or paused job or requests a cooperative stop for a running one.
- `sandbox_steer(job_id, message)` queues a note for an approved job. The
  worker consumes pending notes at a steering boundary. Do not include secrets.
- `sandbox_resume(job_id, extra_steps?, extra_deadline_seconds?, max_cost_usd?)`
  re-queues a paused job after verified VM cleanup and requests supervisor
  startup. It does not retry an uncertain VM.
- `sandbox_review` shows bounded excerpts and file lists from completed or
  partial review bundles. Guest text and patches are untrusted; submitting or
  reviewing a job never applies a patch to your checkout. The tools redact
  matching configured provider keys, not arbitrary secrets a worker may have
  included in its files or report.
- `propose_sandbox_apply(job_id, sources?, files?, allow_overwrite?)` puts the
  selected Git and folder exports from a finished job into **one** F9 approval.
  Use `source:relative/path` to disambiguate filenames. Approval rechecks the
  selected bundle digest and all target paths before writing. For overlapping
  Git text edits, F9 can preview a clean 3-way merge. If a previously strict
  apply now needs a merge, approval rejects it without writing; create and
  review a new F9 proposal. True conflicts return bounded, redacted diff3
  excerpts for the head agent to resolve manually, without editing host files.
  Non-conflicting dirty Git trees are allowed; files targeted by Git untracked exports
  require `allow_overwrite=true`. Folder replacements and deletions do not get
  Git conflict checks. Approval changes only the working trees; it never stages
  or commits. If the outcome is unknown, inspect for partial changes before retrying.

These tools are head-agent only. Host settings `AI_AGENT_SANDBOX_QUEUE_DB`
(default `D:\NightShift\sandbox_queue.sqlite3`) and `AI_AGENT_SANDBOX_RUNS_ROOT`
(default `D:\NightShift\sandbox_runs`) select operator-controlled local paths.
On Windows, approval requests an unelevated detached supervisor when the broker
is installed. The queue lock prevents duplicate supervisors. Set
`AI_AGENT_SANDBOX_AUTO_START_RUNNER=0` to run `serve` manually. A launch attempt
is not confirmation the job started; use `sandbox_status` to check.

The detached supervisor exits if cleanup holds the queue. After the operator
reconciles that exact job, run `python -m night_shifts.sandbox_runner serve`
against the same database to resume already queued jobs. Neither the chat tools
nor the supervisor reconciles or retries an uncertain VM automatically.

### Long-horizon runs

Proposals support up to 86,400 seconds, 2,400 model steps, and 10,000 tool
calls. For new runs longer than an hour, an omitted or zero `max_cost_usd`
becomes a $10 estimated-cost cap. When capacity permits, jobs can run in
parallel even if their write scopes overlap. Set `allow_overlap=false` on
one job to serialize it against overlapping scopes. The jobs still edit
independent guest workspaces; applying their exports remains an F9 approval.

At Gate C epoch boundaries, the runner saves the continuation metadata and
validated guest changes in `<review_dir>/checkpoints`, retaining five epochs.
Quota, stall, budget, and low-disk pauses release their VMs. After fixing the
pause cause, resume boots a fresh VM from the same approved preview and verifies
that its replayed changes match the latest published checkpoint before calling
the model. Work since the last checkpoint may need to be redone. If no epoch
was published (for example, a pre-start disk pause), resume starts from the
approved snapshot. Older Gate C versions can still run compatible jobs but
lack the new epoch, steering, and budget hooks.

Windows runners request that the host stay awake while jobs are active. The
runner checks for at least 15 GiB of free space before starting and at epoch
checkpoints on the work and review volumes and, by default, the broker install
volume. If the broker's protected VM storage is on a different volume, set
`AI_AGENT_SANDBOX_STORAGE_ROOT` to that location (for example,
`D:\AiAgentSandbox`) in the supervisor's environment.
