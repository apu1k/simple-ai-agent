param(
    [Parameter(Mandatory=$true)][string]$BrokerExePath,
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$BrokerExeSha256,
    [Parameter(Mandatory=$true)][ValidatePattern('^S-1-5-21-\d+-\d+-\d+-\d+$')][string]$OperatorSid,
    [ValidateRange(1, 8)][int]$MaxActiveSandboxes = 3,
    [ValidateRange(1024, 32768)][int]$MaxTotalMemoryMb = 12288,
    [ValidateRange(1, 16)][int]$MaxTotalCpus = 8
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
$workerImage = Join-Path $root 'worker-v2.vhdx'
if (-not (Test-Path -LiteralPath $workerImage)) {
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

# Write protected multi-VM capacity config.
$configObj = [ordered]@{
    max_active_sandboxes = $MaxActiveSandboxes
    max_total_memory_mb  = $MaxTotalMemoryMb
    max_total_cpus       = $MaxTotalCpus
}
$configPath = Join-Path $root 'state\broker_config.json'
$configJson = ($configObj | ConvertTo-Json -Compress)
[IO.File]::WriteAllText($configPath, $configJson, [Text.UTF8Encoding]::new($false))
Set-Acl -LiteralPath $configPath -AclObject $fileSd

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
Write-Output ("UPGRADED_TO_RUST_BROKER sha256={0} max_vms={1} max_ram_mb={2} max_cpus={3}" -f $installedHash, $MaxActiveSandboxes, $MaxTotalMemoryMb, $MaxTotalCpus)
