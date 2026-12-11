param(
    [Parameter(Mandatory=$true)][string]$BrokerExePath,
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$BrokerExeSha256,
    [Parameter(Mandatory=$true)][ValidatePattern('^S-1-5-21-\d+-\d+-\d+-\d+$')][string]$OperatorSid,
    [ValidateRange(1, 8)][int]$MaxActiveSandboxes = 3,
    [ValidateRange(1024, 32768)][int]$MaxTotalMemoryMb = 12288,
    [ValidateRange(1, 16)][int]$MaxTotalCpus = 8,
    [string]$StorageRoot = ''
)
# Audited in-place upgrade of \AiAgentSandboxBroker from embeddable Python to
# the compiled Rust static binary (ai-agent-sandbox-broker.exe).
# Preserves worker-v2.vhdx, Hyper-V scripts, SQLite history, and all Gate D1 ACLs.
$ErrorActionPreference = 'Stop'
if ([IntPtr]::Size -ne 8 -or $PSVersionTable.PSEdition -ne 'Desktop') { throw 'Use x64 Windows PowerShell' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
    $identity.User.Value -cne $OperatorSid) { throw 'Same-account explicit Administrator upgrade required' }

$programFiles = [Environment]::GetFolderPath('ProgramFiles')
$root = Join-Path $programFiles 'AiAgentSandbox'
$taskName = 'AiAgentSandboxBroker'

if (-not (Test-Path -LiteralPath $root)) {
    throw 'Existing AiAgentSandbox installation not found; run install_sandbox_broker_task.ps1 first'
}
$scriptsDir = Join-Path $root 'app\night_shifts\backends\hyperv_scripts'
if (-not (Test-Path -LiteralPath (Join-Path $scriptsDir 'create.ps1'))) {
    throw 'Expected Hyper-V scripts missing under AiAgentSandbox\app'
}
$expectedWorkerSha256 = 'b4c599b17b39741f7cf92f9880693fa5e265a373b27848195131f1f7219fa00e'
$cWorkerImage = Join-Path $root 'worker-v2.vhdx'
if (-not $StorageRoot -and -not (Test-Path -LiteralPath $cWorkerImage)) {
    throw 'Expected worker-v2.vhdx missing under AiAgentSandbox'
}

# Validate canonical local non-reparse source binary path and verify exact SHA-256.
if ($BrokerExePath -notmatch '^[A-Za-z]:\\[^\\]' -or [IO.Path]::GetFullPath($BrokerExePath) -cne $BrokerExePath -or
    $BrokerExePath.Substring(2).Contains(':') -or $BrokerExePath -match '[ .]($|\\)') {
    throw 'An absolute, local, canonical BrokerExePath is required'
}
$drive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($BrokerExePath))
if ($drive.DriveType -ne 'Fixed') { throw 'Broker binary must be on a local fixed drive' }
$srcItem = Get-Item -LiteralPath $BrokerExePath -Force
if ($srcItem.PSIsContainer -or ($srcItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Broker binary must be a regular non-reparse file'
}
for ($cursor = $srcItem.Directory; $null -ne $cursor; $cursor = $cursor.Parent) {
    if ($cursor.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse input ancestor refused' }
}

$actualHash = (Get-FileHash -LiteralPath $BrokerExePath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actualHash -cne $BrokerExeSha256) {
    throw "Broker binary SHA-256 mismatch: expected $BrokerExeSha256 got $actualHash"
}

# Verify the broker task exists and is not currently running.
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$task = $folder.GetTask($taskName)
if ($task.State -eq 4) {
    throw 'AiAgentSandboxBroker task is currently running; wait until idle before upgrading'
}

$privateAcl = 'O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
function Set-PrivateAcl([string]$Path) {
    $sd = New-Object Security.AccessControl.DirectorySecurity
    $sd.SetSecurityDescriptorSddlForm($privateAcl)
    Set-Acl -LiteralPath $Path -AclObject $sd
}

# Install binary into protected bin\ directory.
$binDir = Join-Path $root 'bin'
if (-not (Test-Path -LiteralPath $binDir)) {
    [IO.Directory]::CreateDirectory($binDir) | Out-Null
}
Set-PrivateAcl $binDir
$destExe = Join-Path $binDir 'ai-agent-sandbox-broker.exe'
Copy-Item -LiteralPath $BrokerExePath -Destination $destExe -Force
$fileSd = New-Object Security.AccessControl.FileSecurity
$fileSd.SetSecurityDescriptorSddlForm('O:BAG:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)')
Set-Acl -LiteralPath $destExe -AclObject $fileSd

# Optionally migrate heavy VM storage (worker-v2.vhdx, sandboxes\, media\) to a dedicated SSD.
$effectiveStorage = $root
if ($StorageRoot) {
    if ($StorageRoot -notmatch '^[A-Za-z]:\\[^\\]' -or [IO.Path]::GetFullPath($StorageRoot) -cne $StorageRoot -or
        $StorageRoot.Substring(2).Contains(':') -or $StorageRoot -match '[ .\\]$') {
        throw 'StorageRoot must be a canonical local drive subdirectory (e.g. D:\AiAgentSandbox)'
    }
    $storageDrive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($StorageRoot))
    if ($storageDrive.DriveType -ne 'Fixed') {
        throw 'StorageRoot must be on a local fixed drive'
    }
    $oldSandboxes = Join-Path $root 'sandboxes'
    if ((Test-Path -LiteralPath $oldSandboxes) -and (@(Get-ChildItem -LiteralPath $oldSandboxes -Force).Count -gt 0)) {
        throw 'Existing C:\Program Files\AiAgentSandbox\sandboxes is not empty; wait until all VMs are destroyed before moving storage'
    }
    foreach ($sub in @($StorageRoot, (Join-Path $StorageRoot 'sandboxes'), (Join-Path $StorageRoot 'media'))) {
        if (-not (Test-Path -LiteralPath $sub)) {
            [IO.Directory]::CreateDirectory($sub) | Out-Null
        }
        $item = Get-Item -LiteralPath $sub -Force
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing non-directory or reparse StorageRoot entry: $sub"
        }
        Set-PrivateAcl $sub
    }
    $destWorkerImage = Join-Path $StorageRoot 'worker-v2.vhdx'
    if (-not (Test-Path -LiteralPath $destWorkerImage)) {
        if (-not (Test-Path -LiteralPath $cWorkerImage)) {
            throw 'worker-v2.vhdx not found in C:\Program Files\AiAgentSandbox or StorageRoot'
        }
        Copy-Item -LiteralPath $cWorkerImage -Destination $destWorkerImage -Force
    }
    Set-Acl -LiteralPath $destWorkerImage -AclObject $fileSd
    $workerHash = (Get-FileHash -LiteralPath $destWorkerImage -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($workerHash -cne $expectedWorkerSha256) {
        throw "Migrated worker-v2.vhdx SHA-256 mismatch: expected $expectedWorkerSha256 got $workerHash"
    }
    $effectiveStorage = $StorageRoot
}

# Write protected multi-VM capacity (and optional storage_root) config.
$configObj = [ordered]@{
    max_active_sandboxes = $MaxActiveSandboxes
    max_total_memory_mb  = $MaxTotalMemoryMb
    max_total_cpus       = $MaxTotalCpus
}
if ($StorageRoot) {
    $configObj['storage_root'] = $StorageRoot
}
$configPath = Join-Path $root 'state\broker_config.json'
$configJson = ($configObj | ConvertTo-Json -Compress)
[IO.File]::WriteAllText($configPath, $configJson, [Text.UTF8Encoding]::new($false))
Set-Acl -LiteralPath $configPath -AclObject $fileSd

# Only remove the old 5 GB copy on C:\ after StorageRoot and broker_config.json are verified in place.
if ($StorageRoot -and ($StorageRoot -ine $root) -and (Test-Path -LiteralPath $cWorkerImage)) {
    Remove-Item -LiteralPath $cWorkerImage -Force
}

# Update only the ExecAction of \AiAgentSandboxBroker to invoke the Rust binary directly.
$def = $task.Definition
$def.Actions.Clear()
$exec = $def.Actions.Create(0)
$exec.Path = $destExe
$exec.Arguments = ''
$exec.WorkingDirectory = $root
$folder.RegisterTaskDefinition($taskName, $def, 6, 'SYSTEM', $null, 5, $null) | Out-Null

# Confirm hash at installed location.
$installedHash = (Get-FileHash -LiteralPath $destExe -Algorithm SHA256).Hash.ToLowerInvariant()
if ($installedHash -cne $BrokerExeSha256) {
    throw 'Installed binary digest verification failed'
}
Write-Output ("UPGRADED_TO_RUST_BROKER sha256={0} max_vms={1} max_ram_mb={2} max_cpus={3} storage_root={4}" -f $installedHash, $MaxActiveSandboxes, $MaxTotalMemoryMb, $MaxTotalCpus, $effectiveStorage)
