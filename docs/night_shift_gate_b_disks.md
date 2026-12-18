# Gate B2: approved input staging and VM disks

## B2.1: stage a reviewed workspace on the host

Use the [B1 guide](night_shift_gate_b_preview.md) to create a profile and save a **full** preview. Read the file list and warnings, then copy `preview_sha256` from the exact preview you intend to approve. From the project environment:

```powershell
python -m night_shifts.gate_b_stage D:/NightShift/workspace.json D:/NightShift/workspace-preview.json D:/NightShift/staging/example-input --approve-preview-sha256 <reviewed-preview-sha256>
```

Replace the angle-bracket placeholder with the digest. Use an existing, operator-controlled parent, outside every source, and a **new** destination directory. The command does not mount a disk, boot a VM, access a network, or execute source files. The digest binds the reviewed contents and settings; it is not authentication from an arbitrary caller. This command is for the operator, not a tool available to a worker/model or an elevated service.

The command refuses a changed profile, altered preview, changed Git revision/upstream tip, or changed selection/bytes. It streams approved files into `workspace/<name>` and reads them back to check the exact paths and hashes. It writes only the portable `manifest.json` into the staging directory, not the preview or absolute host paths. `sealed.json` records the two digests and is written last. Existing destinations are never overwritten; a failure attempts to remove only the fresh staging directory and reports if it could not. Use a trusted work directory and don't expose it to a guest or another writer during staging. An interruption can leave an unsealed directory; do not use or resume it. Staging contains the actual input data: review who can read that directory and clean it up when no longer needed.

The seal records verification at staging time. It is not proof that files have not changed since then or that the backing disk was flushed and detached. B2.1 proves no VM isolation or large-disk throughput by itself.

## B2.2: disk-only test, then VM attachment

The attended Windows test uses `scripts/gate_b_disk_smoke.ps1`, with `Open` and `Close` as separate explicit Administrator operations. It is **not** a worker action, automation endpoint, or general disk utility. It can only create a new 256 MiB dynamic VHDX under a unique protected `AiAgentGateB-DiskSmoke-<run-id>` directory in Program Files. It takes neither a disk number nor a path. `Open` uses two independent Windows lookups to cross-check the VHDX-to-disk mapping and initializes only an explicitly verified blank file-backed disk. `Close` validates the creation receipt and the VHDX identity, detaches by exact path, and checks `Get-VHD` again before hashing the detached VHDX. It does not delete the evidence. Nothing is attached to a VM.

1. Prepare a synthetic local folder with a binary file (include an empty directory and a non-ASCII filename). Save its full B1 preview and review the file list and digest while no disk is attached. Generate an independent 32-hex-character run ID for each trial.
2. Approve `Open` for the first ID. If successful, verify that the drive letter still resolves to the reported `volume_path` (for example, with `GetVolumeNameForVolumeMountPointW`) before writing to it. Create a fresh parent directory on that volume, then run B2.1 as the normal user with the reviewed digest and a new child destination there. Verify the seal, the files and their hashes. Approve `Close` for the same run ID and verify the drive was removed and the script reported a detached VHDX hash.
3. Repeat with a fresh disk and run ID, changing one byte in the synthetic source **after** the preview. Require staging to refuse it and leave no staged directory or seal. Approve `Close` even after the expected staging failure, and verify that disk detached as well.
4. No private data, guest-written disk, or existing VM/image is used. The exFAT volume has no per-file access controls; do not treat this scratch drive as private storage. If any elevated operation is interrupted or reports an unknown outcome, stop and inspect attachments before asking for any separately approved recovery. A timeout is not proof of detachment. Retain both test artifacts until reviewed; deletion is separate.

### Live progress (2026-11-27)

- First `Open` stopped before creating a disk: this host uses the versioned `Hyper-V/2.0.0.0` module directory. Module discovery was corrected and checked in native Windows PowerShell with a restricted module path.
- Next `Open` (`cc883ad3944e47fc85a18d124bf5036d`) created the new exFAT VHDX and reported `E:`. The unelevated check matched `E:` to the exact volume GUID. Staging stopped before copying any payload: on this exFAT volume, `GetFileInformationByHandleEx(FileAttributeTagInfo)` returned WinError 87; a diagnostic on the same directory handle confirmed `FileBasicInfo` works instead.
- `Close` reported the VHDX detached with SHA-256 `835ca97b9051b348ce003963fe27cd2daff0398d004473c7ded0518cf7fed6c7`. An independent check found both the temporary drive letter and the volume GUID path gone. The backing file is retained under Program Files; no VM or Gate A image was touched.

**Windows disk-only acceptance passed** after switching the no-follow handle query to `FileBasicInfo`. In both trials the unelevated process checked the drive-letter-to-volume-GUID mapping before writing, and after `Close` the Windows drive list returned to its baseline and the exact volume path was gone. No real workspace data, VM or Gate A image was used.

| Trial | Result | Scratch run ID | Detached VHDX SHA-256 |
| --- | --- | --- | --- |
| Approved copy | Two files (1,048,606 bytes, including `mésure.bin`) and an empty directory staged and independently read back; manifest and seal matched. | `cfe9afae2e1049f48390c06bd59bf359` | `59305686dac94a6080c917ad3f8356f5806b27f304153b4b01f16a1e8bd2f345` |
| Same-size one-byte change | Staging exited 2 with `file bytes changed after review`; no partial directory or seal remained. | `5d59b771934b43b9b92c90cf32744839` | `92650b59aec47d3aa6c42b018ebb9bf70ccb565939b5aa67b09cbe2e529d2b5f` |

The backing files are retained in the corresponding `AiAgentGateB-DiskSmoke-<run-id>` directories under Program Files. The approved-copy disk contains its manifest and synthetic fixture and can be considered for a separately reviewed read-only guest smoke test. These trials do not prove guest compatibility, large-workspace performance or the result-disk path.

### Next live check: Ubuntu reads the Windows-staged disk

The first guest check is an **attended compatibility smoke test**, not the new worker image. Boot the reviewed Ubuntu live media in a fresh offline Gen 2 VM, with no OS hard disk, no NIC, no shared host files and no output disk. Use the successful **synthetic** fixture above. Verify its retained VHDX hash before copying it into protected run storage; attach **only a differencing child of the verified copy** at the reviewed SCSI slot. Do not boot an installer onto the fixture or attach the retained evidence disk. The Gate A base and scheduled task are out of scope.

Build the **separate non-bootable verifier DVD** without elevation from the reviewed checkout. It contains only `night_shifts/guest/gate_b_disk_smoke.py` as `/verify.py`, no fixture or user data. Choose a fresh 32-hex-character run ID, use it for the filename and record the printed SHA-256:

```powershell
$run = [guid]::NewGuid().ToString('N')
python -m night_shifts.gate_b_guest_smoke_media "D:/NightShift/staging/b2-verify-$run.iso"
```

The attended host script is `night_shifts/backends/hyperv_scripts/gate_b_guest_vm_smoke.ps1`. Review and approve each mutating phase separately with the same run ID; `Prepare` and `Start` also need the verifier DVD's SHA-256. Run with Gate A idle and leave other VMs off for the duration of the experiment.

| Approval | What it does |
| --- | --- |
| `Prepare` | Copies and verifies the pinned Ubuntu ISO, verifier DVD, and detached synthetic input in a new protected media directory in Program Files. Stores the run lock and preparation receipt in a separate protected control directory. No VM is created. |
| `Start` | Creates one 256 MiB differencing VHDX, then creates and verifies an offline Gen 2 VM (4 GiB RAM, two vCPUs, no network adapters or enabled integration services, no checkpoints). SCSI slots 0/1 hold the Ubuntu/verifier DVDs, and slot 2 holds only the overlay. Boots the Ubuntu DVD and returns the exact VM name and GUID for basic VMConnect. |
| `Retire` | After recording the guest result, stops and unregisters only the receipt-bound VM, verifies absence and lack of media references, rechecks the original fixture, and removes the four run-owned media files. The receipts stay. The script does not traverse or delete the Hyper-V configuration tree. |

`Inspect` only reads inventory and receipt presence. If any phase fails or times out, inspect before considering a separately approved action. Incomplete ownership/device bindings are intentionally not recovered automatically. The host script does not launch VMConnect, mount or format a volume, touch the installed Gate A task, or boot the Gate A image.

The locally available boot DVD is `D:\NightShift\sources\ubuntu-24.04.5-live-server-amd64.iso`; its SHA-256 is `97f3d7ffb032c3eb3b23d2c8be9cc76e60c2c1f2c0146ba5ba9fe01cafae0fd8`, matching the previously reviewed media. The Hyper-V launch review must bind the run's exact installer DVD, verifier DVD, and input overlay separately, and boot only the Ubuntu DVD.

In VMConnect, use the Ubuntu **live shell**, not the installation workflow. Use `lsblk -S -o NAME,HCTL,TYPE,MODEL` and `lsblk -o NAME,TYPE,PKNAME,SIZE,FSTYPE,LABEL,PARTUUID,MOUNTPOINTS` to match the 256 MiB input disk and its exFAT partition to the reviewed slot and inventory; stop on ambiguity. A device name such as `/dev/sda1`, or the `NSB2SMOKE` label alone, is not identity. Also identify the distinct optical verifier volume (`NSB2VERIFY`), not the Ubuntu boot DVD. From the live shell, after identifying both exact devices, replace the uppercase placeholders below with the observed paths and staging directory; do not run the placeholders literally:

```bash
sudo mkdir -p /mnt/night-shift-b2-input /mnt/night-shift-b2-verifier
sudo mount -t exfat -o ro,nodev,nosuid,noexec INPUT_PARTITION /mnt/night-shift-b2-input
sudo mount -t iso9660 -o ro,nodev,nosuid,noexec VERIFIER_DVD /mnt/night-shift-b2-verifier
findmnt --mountpoint /mnt/night-shift-b2-input -o SOURCE,FSTYPE,OPTIONS
uname -r
ls -la /mnt/night-shift-b2-input
python3 -I -B /mnt/night-shift-b2-verifier/verify.py STAGED_ROOT \
  --manifest-sha256 a96ea476bff8e9445ee37006dbf5ed5555befb88b2afc2f7636e717c6d5ac59e \
  --preview-sha256 d2e5ca989c3595f8c1c1aec67e8397403516b69b0932557437758aa9b82e29e3
```

`STAGED_ROOT` is the relative directory containing `workspace/`, `manifest.json` and `sealed.json`. No formatting, no write probe on the input, and never run code from the input disk. The verifier compares the mount flags and mounted device number, then the manifest, seal, names, empty directories and bytes with the separately held host preview.

| Expected host value (successful-copy fixture) | Pin |
| --- | --- |
| Detached VHDX SHA-256 | `59305686dac94a6080c917ad3f8356f5806b27f304153b4b01f16a1e8bd2f345` |
| `--manifest-sha256` | `a96ea476bff8e9445ee37006dbf5ed5555befb88b2afc2f7636e717c6d5ac59e` |
| `--preview-sha256` | `d2e5ca989c3595f8c1c1aec67e8397403516b69b0932557437758aa9b82e29e3` |

A pass reports `verified_read_only`, **two files, 1,048,606 bytes, and two directories including the source root**. Record the guest kernel version and mount flags, remove the test VM and its overlay by exact run identity, and check that neither is attached or left registered. Recheck the approved VHDX hash. If state is unknown, inspect first; don't retry or clean up by prefix. This check proves exFAT interoperability on the live kernel only; the reviewed mount service, final image and Gate A regression run still follow.

**Windows follow-up:** The first successful `Open` assigned a drive letter before formatting; Explorer noticed the raw scratch partition and asked to format it. Dismiss that prompt; don't use Explorer to format the disk. The follow-up delays letter assignment until after exFAT formatting and volume verification. The updated ordering still needs its own live check; the earlier disk-only results used the original ordering.

### Automated Ubuntu smoke check (in preparation)

The attended run (`66805cab83414bf2a2e628d70735be02`) reached Ubuntu and identified the 256 MiB disk at SCSI slot 2, but did not produce a verification receipt. VMConnect's **Type Clipboard Text** did not reproduce the commands reliably. The first cleanup refused the legacy shared directory because of extra ACL grants. A separately approved VM-only cleanup stopped and unregistered the exact attended VM; the remaining VM IDs were unchanged. Its old copied media and permissions were left in place.

For fresh runs the host uses three sibling directories in Program Files: `AiAgentGateB-GuestSmoke-<run-id>-control` (lock and receipts), `...-media` (copied ISOs, input parent and child), and `...-hyperv` (configuration). Only the first two are trusted throughout the run. The script checks the Hyper-V directory before handing it to Hyper-V, then verifies VM placement from the Hyper-V inventory and does not trust files inside that tree. This keeps Hyper-V's VM-specific grants away from the receipts without allowing those grants through the control-directory ACL check. The legacy layout is not opened, migrated or repaired.

For the replacement test, `night_shifts.gate_b_guest_auto_media` builds a new run-specific, non-bootable `CIDATA` ISO. Use the same pinned Ubuntu live DVD and a fresh differencing copy of the same synthetic input. The seed includes only the fixed guest runner and verifier, uses normal NoCloud `runcmd` (not autoinstall), and writes both programs only to the live guest's `/run`. The runner checks the live environment and expected partition UUID, SCSI slot, capacity, filesystem and label. It sets the block device read-only, verifies the mount and approved workspace, then unmounts it. No commands are read from the input disk. COM1 receives only a fixed run-specific receipt probe and returns a bounded JSON result; it is not an interactive shell or a data-transfer channel. A receipt is not proof of host cleanup.

Build the seed for a fresh run ID without elevation:

```powershell
$run = [guid]::NewGuid().ToString('N')
python -m night_shifts.gate_b_guest_auto_media $run "D:/NightShift/staging/b2-auto-$run.iso"
```

Use the reported SHA‑256 as `-VerifierSha256` for `Prepare`, `Start` and `Collect`. Use `-Automated` and the same fresh run ID for each action, including `Retire`. `Start` binds one COM1 pipe to the new VM; COM2 remains unconfigured. Allow the live DVD and cloud-init to boot before requesting `Collect`. The collector checks the VM ID, media paths, serial configuration and the connected pipe's ACL before sending the fixed probe. It accepts only the exact fixture receipt for that run and saves `guest-observation.json` under the protected control directory. A timeout or malformed receipt is not a pass and does not stop or restart the guest; inspect before further action. The boot media, collector and exact-run cleanup need preflight and separate live approval. No Gate A image or scheduled-task changes are needed.

### Automated live attempt (2026-11-28)

- `Prepare` for `2d4777e36a204c1ca403bf8358409d11` verified the hashes of all three copied media files, confirmed the original and copied parent VHDXs were detached, and read back `prepared.json` from the separate control directory. It created no VM.
- `Start` registered the exact offline Gen 2 test VM (`f1c59ec6-21d2-4fc3-a211-5cd3f9f91128`), attached the two DVDs and the differencing child to their expected slots, and configured COM1. The final directory guard refused to power it on. Read-only inspection confirmed the VM was **Off** and no other VM was active. The control directory retained a protected ACL with no extra entries. The separate media directory, however, had new entries for the Windows `Virtual Machines` group and `VmWorkerProcess` capability, including a Full Control grant to the latter. See [the earlier capability identification](night_shift_pipe_security_review.md). Separating the receipts worked; assuming the attachment directory would retain the same strict ACL did not.
- No permissions were repaired, no start was retried, and no Ubuntu receipt was obtained. Leave the registered-but-off VM and its disposable media alone until separately approved. Do not reuse the partially completed run or add Hyper-V grants to the trusted control ACL allowlist. Before another launch, review how to separate the pinned media from paths Hyper-V manages and verify the exact attachment identities and access.
- **Cause:** the guard assumed the media folder would keep its strict ACL after attachment. Attaching files from a folder makes Hyper-V grant itself access to that folder, so the pre-boot recheck could never pass. The same assumption also blocked cleanup of the attended run, and would have blocked `Collect` and `Retire` here. The first separation test modelled the grant on the wrong directory.
- **Fix:** the control directory keeps the strict check. The media directory is strict only until attachment. Afterwards it may carry only the two observed Hyper-V grants (`S-1-5-83-0` and the `VmWorkerProcess` capability) plus the exact VM account derived from its GUID; any other write grant is refused. Trust in the media comes from SHA-256: the boot ISO, seed ISO and input parent are re-hashed immediately before `Start-VM` and again after the VM is unregistered, before deletion. The original fixture stays in its own protected directory, is never attached and is re-hashed during cleanup. `Inspect` reports such a folder as `hyperv_managed`.
- The partial run `2d4777e36a204c1ca403bf8358409d11` is not resumed. Retire its registered-but-off VM by exact identity, then use a fresh run ID and seed ISO.
- That run was retired: the exact Off VM was unregistered, other VM IDs were unchanged, the original fixture and copied media re-hashed correctly after removal, and only the four media files were deleted. Its receipts remain. The relaxed media check accepted the live Hyper-V grants.

### Fresh automated run `c0cfbf9eb02a422988092264e9d9ddcd` (2026-11-28)

- `Prepare` verified all three media hashes and read back the control receipt. `Start` created VM `b7a5d406-6804-4ebc-a3e5-8bdd209894b7` with no NIC, no enabled integration services and only COM1 configured. After attachment the media folder held only the reviewed Hyper-V grants; all three media were re-hashed immediately before boot and the VM was observed **Running**. The 3.8 GB boot ISO was hashed once in `Start` (just before boot) to stay inside the 60-second elevation limit.
- `Collect` connected to COM1 but stopped at the pipe ACL check **before sending the probe or reading data**. The live pipe (owner SYSTEM) grants Everyone `0x00120089`, SYSTEM, Administrators, Hyper-V Administrators (`S-1-5-32-578`), this exact VM and the `VmWorkerProcess` capability full control (`0x001f01ff`). This matches the ACL already documented in [the pipe security review](night_shift_pipe_security_review.md), which keeps the plaintext path blocked and forbids widening the allowlist to Everyone, Hyper-V Administrators or the worker capability. The collector was written against an allowlist that review had already shown cannot pass. The derived VM SID matched Windows' own translation.
- No Ubuntu receipt has been obtained. The VM was left running; nothing was stopped, retired or retried. Collecting needs an explicit decision on the COM1 trust boundary for this synthetic receipt; it is not an automatic fix.

### Remaining disk and guest design

- Keep the passing Gate A image untouched. Use a fresh run-owned input VHDX and a separately bounded output VHDX. Candidate input filesystem: **exFAT**, to fill from Windows and mount read-only in Ubuntu. Verify the exact guest kernel's exFAT support and test portable names, binary data and disk size before committing to it. Unix executable bits come from the manifest, not the transport filesystem.
- Separate privileged disk setup/teardown from copying. Format only the new, blank VHDX positively identified by its backing file and attachment; fail closed on ambiguous mapping. Do not accept a raw physical disk number from the caller. Stage directly onto the mounted input volume to avoid an extra full-size copy. Dismount and record the exact sealed VHDX hash outside the disk. Check identity, capacity/free-space bounds, and ownership again before attachment.
- Do not assume Hyper-V has a read-only switch for an ordinary virtual hard disk. The planned fallback is an immutable input VHDX parent with a run-owned differencing child attached at a fixed SCSI slot, and `ro,nodev,nosuid,noexec` on the guest input mount. Never merge the child back. The disposable VM cannot change the approved parent through that child, even if the child is writable at the virtual hardware layer.
- The guest must distinguish system, input and output devices by their expected attachment identity, not by enumeration order. Refuse missing or ambiguous disks; never format an unidentified device. Do not mount a guest-written output disk on the Windows host in B2. Review the output extraction boundary in B4.
- Live acceptance requires separately approved disk/image/VM operations. First do a small disk-only round trip, including one failed stage with verified dismount. Then use a **new** guest image and rerun Gate A, including cleanup. Verification includes absence of run-owned VM/disk attachments afterwards and the unchanged original image hash. COM1 carries control only.
