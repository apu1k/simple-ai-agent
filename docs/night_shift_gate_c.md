# Gate C: one bounded coding job on the Gate B worker

Gate C uses the Gate B preview, read-only workspace DVD, offline VM, and review
bundle. The host owns one provider client and forwards only the six workspace
RPCs. Build/test shell commands execute inside the guest, never on Windows.
Guest output is untrusted, and review patches must not be applied automatically.
`completed` is a model submission, not a claim that tests passed.

## Worker image and dependencies

Keep the Gate A base and passing Gate B image unchanged. Build a **new worker
clone** and run the existing `build_worker_rootfs.sh` on it so the guest shell
does not reset the venv `PATH`. The daemon defaults `--venv-bin` to
`/opt/night-shift/venv/bin`; no new systemd flag is required. The worker project
checkout does not include a virtual environment or provider credentials.

1. On a **trusted** Ubuntu x86-64 / CPython 3.12 environment, resolve
   `night_shifts/guest/requirements-worker.in` into a reviewed, fully pinned
   requirements lock with hashes for every dependency. For example, use
   `pip-compile --generate-hashes --no-emit-index-url requirements-worker.in -o requirements.lock`
   and `python -m pip download --only-binary=:all: --require-hashes -r requirements.lock -d wheelhouse`.
   Download is an image-building step only. Review the index and the resulting
   lock; do not resolve project/model-provided URLs in the image installer.
2. With only the **new clone** attached and mounted at a separate ext4
   mountpoint inside WSL, run as root:
   `bash install_worker_venv.sh /mnt/night-shift-clone /path/to/wheelhouse /path/to/requirements.lock`.
   Use LF copies of the shell scripts if the Windows checkout converted line
   endings. The installer starts a network namespace with no network, copies
   trusted wheels to a temporary guest directory, installs wheel-only with hashes,
   and checks `pip check`, `pytest`, `ruff`, and `mypy` as `night-shift`. It does not
   mount host directories or alter guest DNS. It refuses to overwrite an existing
   environment; preserve a failed clone for inspection or discard it separately.
3. Unmount and detach the clone. Record the VHDX SHA-256 and use it as the pinned
   worker hash in live runs. The default dependency set omits PyTorch and
   `sentence-transformers`; embedding-dependent tests need a separate approved
   build. Start with targeted tests: Windows-specific Hyper-V/UI functionality
   does not become available inside the Linux guest.

## Running a job

Use the **normal, non-elevated** Windows process. The default controller needs
Hyper-V lifecycle rights; if those are not already available unelevated, stop
and use an approved narrow lifecycle broker before running live Gate C. Do **not**
work around this by elevating the entire CLI, running the model as SYSTEM, or
adding a Windows account to a privileged group without separate authorization.
The model loop and guest-result parser do not belong in the lifecycle helper.
Use `--stage-iso` (unelevated) to build the verified input ISO, start the VM
through a narrow elevated/brokered lifecycle step, attach unelevated with
`--attach-staged <staged.json> --vm-id <guid>` over `AF_HYPERV`, and then
destroy the VM via the lifecycle step.

**Synthetic smoke** (only generated data is sent):

```powershell
python -m night_shifts.gate_c_live --fixture --provider <key> --model <id> `
  --worker-vhdx <new-worker.vhdx> --worker-sha256 <sha256> --print-patch
```

Fixture success requires a completed model turn, guest pytest success with the
original test file, a nonempty patch, and untouched host fixture files. Review
`summary.json` and the patch, and verify the exact VM and its disposable disk
are gone. This is a smoke test against a trusted image, not attestation against
a compromised guest.

**Real repo**: choose a trusted provider explicitly. Even though the VM is
network-off, the **host** sends task text and guest tool observations (which may
contain private source snippets) to that provider. Use a deliberate preview and
inspect the entire manifest; a file-name warning is not a secret scanner. For
example, repeat the same revision, provenance and exclusions in both commands:

```powershell
python -m night_shifts.gate_c_live --repo C:\data\git\private\ai_agent `
  --allow-unpublished --exclude '**/.env*' --exclude '**/providers.toml' `
  --preview-only --provider <key>
python -m night_shifts.gate_c_live --repo C:\data\git\private\ai_agent `
  --allow-unpublished --exclude '**/.env*' --exclude '**/providers.toml' `
  --approve-preview <reviewed-preview-sha256> --provider <key> --model <id> `
  --worker-vhdx <new-worker.vhdx> --worker-sha256 <sha256> --task-file <trusted-task.txt> --print-patch
```

Use `--upstream refs/remotes/...` instead of `--allow-unpublished` to require
local evidence that the selected commit was published. Only committed Git blobs
are staged, not working-tree edits or untracked files.

**Multi-source workspace:** use `--profile <profile.json>` instead of `--repo`.
For example, attach a writable Git snapshot and a read-only reference folder:

```json
{
  "version": 1,
  "sources": [
    {"name": "code", "kind": "git", "path": "C:/projects/app", "access": "writable", "allow_unpublished": true},
    {"name": "reference", "kind": "folder", "path": "C:/review/reference", "access": "read-only"}
  ]
}
```

Set provenance, revision and exclusions in the profile, not on the command
line. Run `--profile <profile.json> --preview-only`, review every source, then
repeat with `--approve-preview <sha256> --stage-iso` (or the direct-run arguments
above). Staging saves its own profile copy. `--attach-staged` uses that copy
and requires an explicit provider and task for real workspaces. All sources
are subject to credential-like filename checks. Work and review directories
must be outside every source; a review directory must not contain a source
either. Read-only-only profiles are valid for review tasks. With
`--print-patch`, `patch_paths` maps writable Git source names to their exported
patches; folder changes are listed in `summary.json` instead.

**Limits and compaction:** defaults are `--max-steps 48`, `--max-tool-calls 200`
and `--deadline-seconds 900`; allowed maxima are 200 turns, 500 total calls and
7,200 seconds, with at most 16 calls in one model reply. By default, after
512 KiB of estimated local history, Gate C can mask older large tool results
and edit arguments while keeping the original instructions and the latest four
tool turns. Tune with `--compact-trigger-kb` (`0` disables it) and
`--keep-recent-steps`. This is deterministic, with no extra summarization
request. For compatible stateful providers, the next request starts a fresh
chain from replayed history; it does not rerun the summarized tools. This
reduces context for future requests, not data already sent to the provider.
The 2 MiB local hard cap still applies if compaction cannot make enough room.

The model transcript in `summary.json` records step/tool/result status and
elapsed time without arguments or tool output. `session_output.compactions`
reports the number of times history was shortened. The final model text can
still contain work-derived material. A partial run may export usable edits
with a non-success status. Deadline enforcement is cooperative around
synchronous provider calls, with SDK timeouts narrowed for clients supporting
worker request limits; it is not a hard cancellation SLA.

## Live verification log

- **Worker image (`worker-v2.vhdx`):** cloned from `worker-v1.vhdx` (Gate A and
  Gate B images untouched). Seeded offline (`unshare --net -- chroot`) with 91
  hash-locked Linux x86_64 / CPython 3.12 wheels (`pip check`, `pytest`, `ruff`,
  `mypy` verified as `night-shift`, `--without-pip` wheel bootstrap).
  - Path: `D:\NightShift\worker-v2\worker-v2.vhdx`
  - SHA-256: `b4c599b19d72aff24e79ecabd2dd9517ed50be0b06467022c62bbd4ee394a00e`
- **Synthetic fixture live run (`gate-c-9pv7edfo`, 2026-12-02):**
  - Provider / model: `openai` / `gpt-6.2-sol`
  - Lifecycle separation verified live: VM `0091186f-3942-4101-aa89-1e0e1536d847`
    started/destroyed via narrow elevated calls; `gate_c_live.py --attach-staged`
    connected **unelevated** over `AF_HYPERV` ↔ `AF_VSOCK` with no network adapter.
  - Guest verified `read_only_verified: true` and `venv_present: true`
    (Linux `6.8.0-139-generic`, Python `3.12.3`).
  - Result: `completed` in 4 steps / 3 tool calls (`read_file`, `apply_patch`,
    `run_command` `python -m pytest -q` → `1 passed`), `fixture_check_passed: true`,
    174-byte unified diff exported to
    `D:\NightShift\gate-c-runs\gate-c-9pv7edfo\review\sources\code\changes.patch`,
    host fixture originals unchanged, VM + differencing VHDX + temp ISO destroyed
    (`remaining_vms=0`).
