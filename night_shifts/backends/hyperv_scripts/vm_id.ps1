param(
    [Parameter(Mandatory = $true)][string]$VmName,
    [Parameter(Mandatory = $true)][string]$OwnerMarker
)
$ErrorActionPreference = 'Stop'
$vms = @(Get-VM -ErrorAction Stop | Where-Object { $_.Name -ieq $VmName })
if ($vms.Count -ne 1) {
    throw "Expected exactly one VM named '$VmName', found $($vms.Count)"
}
$vm = $vms[0]
if ($vm.Name -cne $VmName -or $vm.Notes -cne $OwnerMarker) {
    throw 'Refusing to read VM ID without the expected night-shift owner marker'
}
$vm.Id.ToString()
