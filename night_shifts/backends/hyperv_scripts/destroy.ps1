param(
    [Parameter(Mandatory = $true)][string]$VmName,
    [Parameter(Mandatory = $true)][string]$OwnerMarker,
    [Parameter(Mandatory = $true)][string]$DiskPath
)
$ErrorActionPreference = 'Stop'
# Do not interpret an inventory failure as permission to delete a disk.
$inventory = @(Get-VM -ErrorAction Stop)
$namedVms = @($inventory | Where-Object { $_.Name -ieq $VmName })
if ($namedVms.Count -gt 1) {
    throw 'Refusing to destroy an ambiguous night-shift VM name'
}
if ($namedVms.Count -eq 1) {
    $vm = $namedVms[0]
    if ($vm.Name -cne $VmName -or $vm.Notes -cne $OwnerMarker) {
        throw 'Refusing to destroy a VM without the expected night-shift owner marker'
    }
    $vmId = $vm.Id
    if ($null -eq $vmId -or $vmId -eq [guid]::Empty) {
        throw 'Refusing to destroy a VM without an observed VM ID'
    }
    if ($vm.State -eq 'Stopping') {
        for ($attempt = 0; $attempt -lt 16; $attempt++) {
            Start-Sleep -Milliseconds 200
            $current = @(Get-VM -ErrorAction Stop | Where-Object { $_.Id -eq $vmId -or $_.Name -ieq $VmName })
            if ($current.Count -ne 1 -or $current[0].Id -ne $vmId -or $current[0].Name -cne $VmName -or
                $current[0].Notes -cne $OwnerMarker) {
                throw 'Exact VM stop was not confirmed; retaining the disposable disk'
            }
            $vm = $current[0]
            if ($vm.State -eq 'Off') {
                break
            }
        }
    }
    if ($vm.State -ne 'Off') {
        for ($stopAttempt = 0; $stopAttempt -lt 10; $stopAttempt++) {
            try {
                Stop-VM -VM $vm -TurnOff -Force -ErrorAction Stop
                break
            } catch {
                Start-Sleep -Milliseconds 300
                $re = @(Get-VM -ErrorAction Stop | Where-Object { $_.Id -eq $vmId })
                if ($re.Count -eq 1 -and $re[0].State -eq 'Off') { break }
            }
        }
    }
    $stopped = @()
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        $stopped = @(Get-VM -ErrorAction Stop | Where-Object { $_.Id -eq $vmId -or $_.Name -ieq $VmName })
        if ($stopped.Count -ne 1 -or $stopped[0].Id -ne $vmId -or $stopped[0].Name -cne $VmName -or
            $stopped[0].Notes -cne $OwnerMarker) {
            throw 'Exact VM stop was not confirmed; retaining the disposable disk'
        }
        if ($stopped[0].State -eq 'Off') {
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if ($stopped.Count -ne 1 -or $stopped[0].Id -ne $vmId -or $stopped[0].Name -cne $VmName -or
        $stopped[0].Notes -cne $OwnerMarker -or $stopped[0].State -ne 'Off') {
        throw 'Exact VM stop was not confirmed; retaining the disposable disk'
    }
    for ($rmAttempt = 0; $rmAttempt -lt 10; $rmAttempt++) {
        try {
            Remove-VM -VM $stopped[0] -Force -ErrorAction Stop
            break
        } catch {
            if ($rmAttempt -eq 9) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
    # A successful command is not an observation. Check both the exact observed
    # VM ID (including a rename) and the sandbox name (including a replacement).
    $inventory = @(Get-VM -ErrorAction Stop)
    if (@($inventory | Where-Object { $_.Id -eq $vmId -or $_.Name -ieq $VmName }).Count -ne 0) {
        throw 'VM absence was not confirmed; retaining the disposable disk'
    }
}
if (Test-Path -LiteralPath $DiskPath -ErrorAction Stop) {
    $disk = Get-Item -LiteralPath $DiskPath -Force -ErrorAction Stop
    if ($disk.PSIsContainer -or ($disk.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Refusing to remove an unexpected disposable disk entry'
    }
    foreach ($remaining in $inventory) {
        if (@(Get-VMHardDiskDrive -VM $remaining -ErrorAction Stop | Where-Object { $_.Path -ieq $DiskPath }).Count -ne 0) {
            throw 'Refusing to remove a disk still referenced by a VM'
        }
    }
    $vhd = @()
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        $vhd = @(Get-VHD -Path $DiskPath -ErrorAction Stop)
        if ($vhd.Count -ne 1 -or $vhd[0].Path -ine $DiskPath -or $vhd[0].VhdFormat -ne 'VHDX' -or
            $vhd[0].VhdType -ne 'Differencing' -or $vhd[0].Attached -isnot [bool]) {
            throw 'Disposable differencing disk detachment was not confirmed'
        }
        if (-not $vhd[0].Attached) {
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if ($vhd.Count -ne 1 -or $vhd[0].Path -ine $DiskPath -or $vhd[0].VhdFormat -ne 'VHDX' -or
        $vhd[0].VhdType -ne 'Differencing' -or $vhd[0].Attached -isnot [bool] -or $vhd[0].Attached) {
        throw 'Disposable differencing disk detachment was not confirmed'
    }
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        try {
            Remove-Item -LiteralPath $DiskPath -Force -ErrorAction Stop
            break
        } catch [IO.IOException], [UnauthorizedAccessException] {
            if ($attempt -eq 39 -or -not (Test-Path -LiteralPath $DiskPath -ErrorAction Stop)) {
                throw
            }
            $recheck = Get-Item -LiteralPath $DiskPath -Force -ErrorAction Stop
            if ($recheck.PSIsContainer -or ($recheck.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Refusing to remove an unexpected disposable disk entry'
            }
            Start-Sleep -Milliseconds 200
        }
    }
}
if (Test-Path -LiteralPath $DiskPath -ErrorAction Stop) {
    throw 'Disposable disk absence was not confirmed'
}
