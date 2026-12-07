# Sandbox Hyper-V preflight

Offline tests cover argument construction, ownership checks, and the broker and
worker protocols. They do not attest a Windows host's Hyper-V permissions,
Task Scheduler ACLs, socket connectivity, or isolation. Do not enable Hyper-V,
install the broker, or start a VM without separate operator approval.

## Before a live check

1. Confirm an approved Windows Hyper-V host, management PowerShell commands,
   sufficient host storage, and a dedicated work root. `preflight.ps1` checks
   command availability, not effective permissions or isolation.
2. Use the reviewed, digest-pinned worker image for the selected gate. Verify
   the image provenance, service configuration and absence of secrets or host
   shares. Keep the original image unchanged.
3. For normal Sandbox operation, use the reviewed [Gate D broker](night_shift_gate_d.md)
   from an unelevated app. Do not elevate the app or whole smoke test to work
   around missing permissions. The direct Gate B/C checks require separately
   approved lifecycle rights; see the [Gate C guide](night_shift_gate_c.md).
4. Review configured CPU, startup memory, virtual disk size and host free space.
   On a live run check the actual settings, that the VM has no switch binding,
   and that the worker attaches only the expected workspace ISO and disk.

## Verify and record

Use the synthetic Gate C broker smoke run documented in Gate D before exposing
real workspaces. Check the socket connection, read-only input, review output and
exact-job cleanup. Review the VM ID, ownership marker, receipts and disk state;
confirm the VM and run-owned attachments are gone and the base image is
unchanged. Keep credentials and unbounded guest output out of verification logs.
If the outcome is uncertain, stop new runs and reconcile only the recorded job.
