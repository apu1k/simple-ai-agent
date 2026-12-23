"""Parse the Windows disk script and exercise its non-mutating mapping guard."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "gate_b_disk_smoke.ps1"
pytestmark = [
    pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell parser required"),
    pytest.mark.slow,
    pytest.mark.integration,
]

_PARSE = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:GATE_B_TEST_SCRIPT, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw (($errors | ForEach-Object { $_.ToString() }) -join "`n") }
"""


def _powershell(code: str, script: Path = _SCRIPT) -> str:
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    proc = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-Command", code],
                          env={**os.environ, "GATE_B_TEST_SCRIPT": str(script)},
                          capture_output=True, text=True, timeout=12)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def test_guest_vm_smoke_checks_exact_identity_before_using_candidate() -> None:
    script = _SCRIPT.parents[1] / 'night_shifts/backends/hyperv_scripts/gate_b_guest_vm_smoke.ps1'
    code = _PARSE + r"""
Set-StrictMode -Version 3
$nodes = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -eq 'Get-OwnedSmokeVm'}, $false))
if ($nodes.Count -ne 1) { throw 'Expected one ownership guard' }
. ([scriptblock]::Create($nodes[0].Extent.Text))
function Get-SmokeInventory { $inventory }
$name = 'night-shift-b2-smoke-fixture'
$owner = 'night-shift-b2-smoke-owner:fixture'
$config = 'C:\Program Files\protected-test\vm-config\night-shift-b2-smoke-fixture'
$id = [guid]::NewGuid()
$bound = [pscustomobject]@{Name=$name;Notes=$owner;Path=$config;Id=$id;Generation=2}
$inventory = @($bound)
if ((Get-OwnedSmokeVm $id).Id -ne $id) { throw 'Exact fixture unexpectedly refused' }
$wrong = [pscustomobject]@{Name=$name;Notes=$owner;Path=$config;Id=[guid]::NewGuid();Generation=2}
$cases = @(@{inventory=@()}, @{inventory=@($wrong)}, @{inventory=@($bound,$wrong)},
    @{inventory=@([pscustomobject]@{Name=$name;Notes='wrong';Path=$config;Id=$id;Generation=2})},
    @{inventory=@([pscustomobject]@{Name=$name;Notes=$owner;Path='other';Id=$id;Generation=2})})
foreach ($case in $cases) {
    $inventory = $case.inventory
    $refused = $false
    try { Get-OwnedSmokeVm $id | Out-Null }
    catch { $refused = $_.Exception.Message -match 'ownership not confirmed' }
    if (-not $refused) { throw 'Ambiguous fixture was not refused' }
}
Write-Output 'verified exact VM ownership guard'
"""
    assert 'verified exact VM ownership guard' in _powershell(code, script)


def test_guest_smoke_keeps_control_records_outside_hyperv_storage() -> None:
    script = _SCRIPT.parents[1] / 'night_shifts/backends/hyperv_scripts/gate_b_guest_vm_smoke.ps1'
    code = _PARSE + r"""
Set-StrictMode -Version 3
$nodes = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in 'Get-SmokePaths','Confirm-SmokeDirectory','Confirm-SmokeMediaDirectory','Get-SmokeVmSid'}, $false))
if ($nodes.Count -ne 4) { throw 'Expected the path, directory, media and VM SID guards' }
foreach ($node in $nodes) { . ([scriptblock]::Create($node.Extent.Text)) }
$programFiles = 'C:\Program Files'
$driveRoot = 'C:\'
$trusted = @('S-1-5-18', 'S-1-5-32-544')
$id = 'a' * 32
$paths = Get-SmokePaths $programFiles $id
foreach ($root in $paths.legacy,$paths.control,$paths.media,$paths.hyperv) {
    if ([IO.Path]::GetDirectoryName($root) -ine $programFiles) { throw 'Run roots must be siblings' }
}
if (@($paths.legacy,$paths.control,$paths.media,$paths.hyperv | Sort-Object -Unique).Count -ne 4) {
    throw 'Run roots overlap'
}
foreach ($key in 'prepared','created','observation','lock') {
    if ([IO.Path]::GetDirectoryName($paths[$key]) -ine $paths.control) { throw "Misplaced run record: $key" }
}
foreach ($key in 'parent','child','boot','verifier') {
    if ([IO.Path]::GetDirectoryName($paths[$key]) -ine $paths.media) { throw "Misplaced media: $key" }
}
if ([IO.Path]::GetDirectoryName($paths.config) -ine $paths.hyperv) { throw 'Misplaced config' }

# Exercise the real ACL guard on synthetic ACLs; no filesystem or Hyper-V changes.
function Get-Item { param($LiteralPath, [switch]$Force)
    [pscustomobject]@{PSIsContainer=$true; Attributes=[IO.FileAttributes]::Directory}
}
$cap = 'S-1-15-3-1024-2268835264-3721307629-241982045-173645152-1490879176-104643441-2915960892-1612460704'
# The exact grants observed on the live media folder after Hyper-V attached the run's media.
$observed = '(A;OICIIO;GA;;;CO)(A;;0x12008f;;;S-1-5-83-0)(A;CIIO;0x80000006;;;S-1-5-83-0)' +
    "(A;OICIIO;GA;;;$cap)(A;;FA;;;$cap)"
$mediaExtra = ''
$controlExtra = ''
function Get-Acl { param($LiteralPath)
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $sddl = 'O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
    if ($LiteralPath -eq $paths.hyperv -or $LiteralPath -eq $paths.legacy) {
        $sddl += '(A;OICI;FA;;;S-1-5-83-0)'
    } elseif ($LiteralPath -eq $paths.media) {
        $sddl += $observed + $mediaExtra
    } elseif ($LiteralPath -eq $paths.control) {
        $sddl += $controlExtra
    }
    $acl.SetSecurityDescriptorSddlForm($sddl)
    $acl
}
function Assert-Refused([scriptblock]$Check, [string]$Message) {
    $refused = $false
    try { & $Check } catch { $refused = $_.Exception.Message -eq $Message }
    if (-not $refused) { throw "Expected refusal: $Message" }
}
$vmId = [guid]'00000001-0002-0003-0405-060708090a0b'
$vmSid = 'S-1-5-83-1-1-196610-117835012-185207048'
if ((Get-SmokeVmSid $vmId) -cne $vmSid) { throw 'Unexpected VM SID derivation' }
Confirm-SmokeDirectory $paths.control $true
Confirm-SmokeMediaDirectory $paths.media ([guid]::Empty)
$mediaExtra = "(A;;FA;;;$vmSid)"
Confirm-SmokeMediaDirectory $paths.media $vmId
Assert-Refused { Confirm-SmokeMediaDirectory $paths.media ([guid]::Empty) } 'Media ACL has an unreviewed grant'
$mediaExtra = ''
Assert-Refused { Confirm-SmokeDirectory $paths.media $true } 'Storage ACL is not protected'
foreach ($extra in '(A;;FA;;;S-1-5-83-1-1-196610-117835012-185207049)','(A;;0x2;;;BU)','(A;;FA;;;WD)') {
    $mediaExtra = $extra
    Assert-Refused { Confirm-SmokeMediaDirectory $paths.media $vmId } 'Media ACL has an unreviewed grant'
}
$mediaExtra = ''
$controlExtra = $observed
Assert-Refused { Confirm-SmokeDirectory $paths.control $true } 'Storage ACL is not protected'
$controlExtra = ''
foreach ($path in $paths.hyperv,$paths.legacy) {
    Assert-Refused { Confirm-SmokeDirectory $path $true } 'Storage ACL is not protected'
}

# The strict media check may run only before attachment; boot and cleanup re-hash the media.
$text = $ast.Extent.Text
$attach = $text.IndexOf('Hyper-V\Add-VMDvdDrive')
$firmware = $text.IndexOf('Hyper-V\Set-VMFirmware')
$boot = $text.IndexOf('Hyper-V\Start-VM')
$unregister = $text.IndexOf('Hyper-V\Remove-VM -VM')
$delete = $text.IndexOf('Remove-Item -LiteralPath $file')
$strict = @([regex]::Matches($text, [regex]::Escape('Confirm-SmokeDirectory $mediaRoot')))
if ($attach -lt 0 -or $strict.Count -ne 2 -or @($strict | Where-Object Index -gt $attach).Count -ne 0) {
    throw 'Strict media ACL check is used after Hyper-V attachment'
}
if ($firmware -lt $attach -or $boot -lt $firmware -or $unregister -lt $boot -or $delete -lt $unregister) {
    throw 'Unexpected launch or cleanup ordering'
}
foreach ($window in $text.Substring($firmware, $boot - $firmware), $text.Substring($unregister, $delete - $unregister)) {
    foreach ($needle in 'Confirm-SmokeMediaDirectory $mediaRoot $id','Confirm-SmokeHash $parent',
        'Confirm-SmokeHash $boot','Confirm-SmokeHash $verifier') {
        if (-not $window.Contains($needle)) { throw "Missing check before boot or deletion: $needle" }
    }
}

$commands = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.Extent.Text -match '\$configRoot\b'}, $true))
if (($commands.GetCommandName() -join ',') -cne
    'Test-Path,Test-Path,New-ProtectedSmokeDirectory,Hyper-V\New-VM') {
    throw 'Unexpected use of the Hyper-V configuration directory'
}
Write-Output 'verified independent storage and unchanged ACL boundary'
"""
    assert 'verified independent storage and unchanged ACL boundary' in _powershell(code, script)


def test_auto_guest_receipt_is_bound_and_strict() -> None:
    from night_shifts.guest.gate_b_disk_auto import COUNTS, MANIFEST, _response

    script = _SCRIPT.parents[1] / 'night_shifts/backends/hyperv_scripts/gate_b_guest_vm_smoke.ps1'
    run_id = 'a' * 32
    good = _response(run_id, {
        'status': 'verified_read_only', 'manifest_sha256': MANIFEST, **COUNTS, 'kernel': '6.8.0-121-generic',
        'unmounted': True,
    }).decode('ascii').strip()
    failure = _response(run_id, {'status': 'verification_failed'}).decode('ascii').strip()
    code = _PARSE + f"\n$ok = '{good}'\n$failed = '{failure}'\n$id = '{run_id}'\n" + r"""
Set-StrictMode -Version 3
$nodes = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -eq 'Convert-SmokeGuestFrame'}, $false))
if ($nodes.Count -ne 1) { throw 'Expected one frame guard' }
. ([scriptblock]::Create($nodes[0].Extent.Text))
$receipt = Convert-SmokeGuestFrame $ok $id
if ($receipt.status -ne 'verified_read_only' -or $receipt.kernel -ne '6.8.0-121-generic') { throw 'Pass not recognized' }
if ((Convert-SmokeGuestFrame $failed $id).status -ne 'verification_failed') { throw 'Failure not recognized' }
$cases = @($ok.Replace($id, 'b' * 32), $ok.Replace('"files":2','"files":"2"'),
    $ok.Replace('"files":2','"files":2,"files":2'), $ok.Replace('"unmounted":true','"unmounted":false'),
    $ok.Replace('"bytes":1048606','"bytes":1048607'), $ok.Replace('a96ea476','deadbeef'),
    ($ok + 'other'), ($ok + "`n"), $ok.Substring(0, $ok.Length - 1), ('x' * 513))
if ($cases.Count -ne 10 -or $cases[-1].Length -ne 513 -or $cases -contains $ok) {
    throw 'Malformed PowerShell test fixtures'
}
foreach ($case in $cases) {
    $refused = $false
    try { Convert-SmokeGuestFrame $case $id | Out-Null } catch { $refused = $_.Exception.Message -match 'receipt' }
    if (-not $refused) { throw 'Invalid guest receipt was accepted' }
}
Write-Output 'verified B2 receipt guard'
"""
    assert 'verified B2 receipt guard' in _powershell(code, script)


def test_windows_disk_smoke_script_parses_without_executing_it() -> None:
    assert "parsed" in _powershell(_PARSE + "\nWrite-Output 'parsed'")


def test_windows_disk_smoke_loads_system_modules_with_restricted_module_path() -> None:
    code = _PARSE + r"""
Set-StrictMode -Version 3
$env:PSModulePath = ''
$system = [Environment]::GetFolderPath('System')
$moduleRoot = Join-Path $system 'WindowsPowerShell\v1.0\Modules'
if (@(Get-ChildItem -LiteralPath $moduleRoot -Directory | Where-Object Name -in 'Hyper-V','Storage').Count -ne 2) {
    Write-Output 'system modules unavailable'
    return
}
$nodes = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -eq 'Import-SmokeModules'}, $false))
if ($nodes.Count -ne 1) { throw 'Expected one module loader' }
. ([scriptblock]::Create($nodes[0].Extent.Text))
Import-SmokeModules $system
if (-not (Get-Command 'Hyper-V\New-VHD' -ErrorAction Stop) -or
    -not (Get-Command 'Storage\Format-Volume' -ErrorAction Stop)) { throw 'Expected disk cmdlets' }
Write-Output 'system modules loaded'
"""
    output = _powershell(code)
    if "system modules unavailable" in output:
        pytest.skip("Hyper-V and Storage system modules required")
    assert "system modules loaded" in output


def test_windows_disk_smoke_assigns_letter_only_after_format_and_volume_check() -> None:
    code = _PARSE + r"""
$commands = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
    $n.GetCommandName() -in 'Storage\New-Partition','Storage\Format-Volume','Storage\Get-Volume',
    'Storage\Add-PartitionAccessPath'}, $true))
$names = ($commands | ForEach-Object { $_.GetCommandName() }) -join ','
if ($names -cne 'Storage\New-Partition,Storage\Format-Volume,Storage\Get-Volume,Storage\Add-PartitionAccessPath,Storage\Get-Volume') {
    throw "Unexpected ordering: $names"
}
if ($commands[0].Extent.Text -match '(?i)-\w*DriveLetter' -or
    $commands[1].Extent.Text -notmatch ' -Partition ' -or
    $commands[3].Extent.Text -notmatch ' -AssignDriveLetter ' -or
    $commands[3].Extent.Text -notmatch ' -InputObject ') { throw 'Unexpected partition/format binding' }
$afterReadback = $commands[2].Extent.EndOffset
$beforeLetter = $commands[3].Extent.StartOffset
$guard = $ast.Extent.Text.Substring($afterReadback, $beforeLetter - $afterReadback)
if ($guard -notmatch 'FileSystem -ine ''exFAT''' -or $guard -notmatch 'throw') {
    throw 'Expected a fatal filesystem check before assigning the letter'
}
Write-Output 'verified command order'
"""
    assert "verified command order" in _powershell(code)


def test_windows_disk_smoke_mapping_rejects_non_scratch_targets() -> None:
    # Execute only the guards found by the parser, not the script or storage cmdlets.
    code = _PARSE + r"""
Set-StrictMode -Version 3
$nodes = @($ast.FindAll({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $n.Name -in 'Confirm-SmokeMapping','Test-SmokeDiskIdentifier'}, $false))
if ($nodes.Count -ne 2) { throw 'Expected both mapping guards' }
foreach ($node in $nodes) { . ([scriptblock]::Create($node.Extent.Text)) }
$path = 'C:\Program Files\AiAgentGateB-DiskSmoke-test\input-smoke.vhdx'
$id = [guid]::NewGuid()
$vhd = @{Path=$path;DiskIdentifier=$id.ToString('B');VhdFormat='VHDX';VhdType='Dynamic';ParentPath=$null;
    Attached=$true;DiskNumber=3;Size=256MB}
$image = @{ImagePath=$path;Attached=$true;DevicePath='\\.\PhysicalDrive3'}
$disk = @{Number=3;Path='storage-path';BusType='File Backed Virtual';Size=256MB;IsBoot=$false;
    IsSystem=$false;IsClustered=$false;IsOffline=$false;IsReadOnly=$false;PartitionStyle='RAW';NumberOfPartitions=0}
Confirm-SmokeMapping $vhd $image $disk $path $id $true
$cases = @(
    @($vhd, 'DiskIdentifier', [guid]::NewGuid().ToString()), @($vhd, 'DiskIdentifier', 'invalid'),
    @($vhd, 'Attached', $false),
    @($vhd, 'ParentPath', 'unexpected-parent.vhdx'), @($vhd, 'DiskNumber', $null),
    @($image, 'ImagePath', 'C:\unrelated.vhdx'), @($image, 'DevicePath', '\\.\PhysicalDrive0'),
    @($disk, 'Number', 4), @($disk, 'Size', 512MB), @($disk, 'BusType', 'SATA'),
    @($disk, 'IsBoot', $true), @($disk, 'IsSystem', $true), @($disk, 'IsReadOnly', $true),
    @($disk, 'PartitionStyle', 'GPT'), @($disk, 'NumberOfPartitions', 1)
)
foreach ($case in $cases) {
    $record, $key, $value = $case
    $prior = $record[$key]
    $record[$key] = $value
    $refused = $false
    try { Confirm-SmokeMapping $vhd $image $disk $path $id $true }
    catch { $refused = $_.Exception.Message -match 'not positively identified|is not blank' }
    finally { $record[$key] = $prior }
    if (-not $refused) { throw ('Expected refusal for ' + $key) }
}
Write-Output ('refused ' + $cases.Count)
"""
    assert "refused 15" in _powershell(code)
