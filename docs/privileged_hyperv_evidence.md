# Legacy Hyper-V host evidence receipts

The fixed host-evidence tool wrapper has been removed. It was not exposed in
any agent profile. The retained helper and collector are not part of the
supported Sandbox workflow. This cleanup does not uninstall a helper, change
its policy, or remove any receipts from an existing Windows installation.

For current Sandbox readiness checks, see the [Hyper-V preflight guide](night_shift_hyperv_preflight.md).
For the supported general launcher, see [Elevated commands](elevated_commands.md).
Do not run the whole application as Administrator.

## Reviewing an existing installation

The legacy host-evidence helper stored protected, create-new receipts under
`AiAgentHyperVEvidence\receipts` in the Windows Program Files known folder:

- `<request-id>.start.json`: claim, input paths, script hashes, elevated
  identity, start time, deadline, and fixed operation.
- `<request-id>.worker.json`: executable and arguments recorded before launch.
- `<request-id>.phase-<fixed-phase>.json`: optional phase-start hints, not
  completion evidence.
- `<request-id>.facts.json`: raw, bounded host facts when available.
- `<request-id>.result.json`: finish time, status, worker exit code, and result.

Preserve existing receipts. A start or phase receipt alone does not establish
completion; a missing outcome means **unknown**. A result is a point-in-time
snapshot, not approval of image provenance, guest contents, pipe ACLs, or VM
creation permissions. Do not rerun the installer or overwrite policy or
receipts to resolve an uncertain outcome.
