# Sandbox on Hyper-V

Sandbox uses the Windows Hyper-V controller for VM lifecycle and an
`AF_HYPERV` / `AF_VSOCK` connection for workspace operations. The Linux worker
boots from a disposable differencing disk and stages workspace input from a
read-only `NSWORKSPACE` ISO. The Windows host owns provider calls and review
export; guest commands run inside the VM. The retired whole-task COM1 transport
is not part of this workflow.

- [Gate B: preview and approve the workspace manifest](night_shift_gate_b_preview.md)
- [Gate C: prepare the worker and run a bounded coding job](night_shift_gate_c.md)
- [Gate D: install the broker and run queued or chat jobs](night_shift_gate_d.md)
- [Hyper-V preflight and live verification](night_shift_hyperv_preflight.md)

## Host and worker requirements

Use a Windows host with hardware virtualization, Hyper-V and its PowerShell
management module. Store a reviewed generation-2 Linux worker VHDX outside the
checkout. Pin its SHA-256 and retain the original read-only. The worker image
must not contain provider credentials, personal files or host mounts. A normal
Linux installer ISO is not a prepared worker image. See Gate C for the worker
services and offline dependencies and Gate D for the broker's pinned image.

`SandboxSpec` defaults to 2 virtual CPUs, 4096 MiB startup memory, a 20 GiB
virtual disk and networking disabled. The Sandbox queue can set its own limits.
`create.ps1` disables dynamic memory and automatic checkpoints, and checks for
switch bindings in offline runs. VM configuration and differencing storage are
ID-scoped. A virtual disk limit is not a physical host storage quota.

## Safety invariants for the controller

1. Generate VM names and paths from trusted sandbox IDs, never task text.
2. Invoke fixed PowerShell commands with structured arguments; do not build shell command strings.
3. Verify ownership markers before every start, pause, stop, or destroy operation.
4. Keep Sandbox worker VMs offline: do not attach a virtual switch.
5. Persist the external VM ID immediately after creation so controller restart cleanup can find it.
6. Make stop and destroy idempotent. Scope reconciliation to precisely owned IDs; an unscoped startup sweep is unsafe while another runner may be active.
7. Destroy a disposable differencing disk only after successful VM inventory, confirmed VM absence and read-back that the VHDX is unattached and unreferenced. If creation itself fails, retain any partial VM/disk and the attempt record for separate exact-resource review; do not roll back from a name alone.

## Recovery

For a queued job with uncertain cleanup, inspect the recorded job and broker
receipts and follow the [Gate D exact-job reconciliation procedure](night_shift_gate_d.md).
Do not run a global VM or directory sweep. A failed inventory is not evidence
that a VM is absent; preserve unknown resources and receipts for review.
