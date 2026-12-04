param(
    [Parameter(Mandatory=$true)][string]$BundlePath,
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{64}$')][string]$BundleSha256,
    [Parameter(Mandatory=$true)][string]$WorkerImage,
    [Parameter(Mandatory=$true)][ValidatePattern('^S-1-5-21-\d+-\d+-\d+-\d+$')][string]$OperatorSid
)
# Separate, reviewed setup. No downloads, launch, repair, overwrite, or retry.
$ErrorActionPreference = 'Stop'
if ([IntPtr]::Size -ne 8 -or $PSVersionTable.PSEdition -ne 'Desktop') { throw 'Use x64 Windows PowerShell' }
$system = [Environment]::GetFolderPath('System')
$env:PSModulePath = [IO.Path]::Combine($system, 'WindowsPowerShell\v1.0\Modules')
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
    $identity.User.Value -cne $OperatorSid) { throw 'Same-account explicit Administrator setup required' }

$programFiles = [Environment]::GetFolderPath('ProgramFiles')
$root = Join-Path $programFiles 'AiAgentSandbox'
$taskName = 'AiAgentSandboxBroker'
$imageSha256 = 'b4c599b19d72aff24e79ecabd2dd9517ed50be0b06467022c62bbd4ee394a00e'
$trusted = @('S-1-5-18','S-1-5-32-544',
    'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
for ($cursor = [IO.DirectoryInfo]$programFiles; $null -ne $cursor; $cursor = $cursor.Parent) {
    $item = Get-Item -LiteralPath $cursor.FullName -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse installation ancestor refused' }
    $acl = Get-Acl -LiteralPath $cursor.FullName
    if ($trusted -notcontains $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value) {
        throw 'Untrusted installation ancestor owner'
    }
    $mask = 0x40 -bor 0x40000 -bor 0x80000 -bor 0x10000000
    if ($cursor.Parent) { $mask = $mask -bor 0x10000 }
    if ($cursor.FullName -ieq $programFiles) { $mask = $mask -bor 0x6 }
    foreach ($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])) {
        if ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) { continue }
        if ($rule.AccessControlType -eq 'Allow' -and $trusted -notcontains $rule.IdentityReference.Value -and
            ([int]$rule.FileSystemRights -band $mask)) { throw 'Replaceable installation ancestor' }
    }
}
if (Test-Path -LiteralPath $root) { throw 'Installation path exists; retain it for review' }
foreach ($inputPath in @($BundlePath, $WorkerImage)) {
    if ($inputPath -notmatch '^[A-Za-z]:\\[^\\]' -or [IO.Path]::GetFullPath($inputPath) -cne $inputPath -or
        $inputPath.Substring(2).Contains(':') -or $inputPath -match '[ .]($|\\)') {
        throw 'An absolute, local, canonical input path is required'
    }
    $drive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($inputPath))
    if ($drive.DriveType -ne 'Fixed') { throw 'Installer inputs must be on local fixed drives' }
    $inputItem = Get-Item -LiteralPath $inputPath -Force
    if ($inputItem.PSIsContainer -or ($inputItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Installer input must be a regular non-reparse file'
    }
    for ($cursor = $inputItem.Directory; $null -ne $cursor; $cursor = $cursor.Parent) {
        if ($cursor.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse input ancestor refused' }
    }
}
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
if (@($folder.GetTasks(1) | Where-Object { $_.Name -ieq $taskName }).Count) {
    throw 'Task exists; do not replace or retry installation'
}

# Read a bounded snapshot; verify the exact bytes before unzipping.
$inputStream = [IO.File]::Open($BundlePath, 'Open', 'Read', 'Read')
try {
    if ($inputStream.Length -lt 1 -or $inputStream.Length -gt 64MB) { throw 'Bundle size limit' }
    $bytes = New-Object byte[] ([int]$inputStream.Length)
    $offset = 0
    while ($offset -lt $bytes.Length) {
        $n = $inputStream.Read($bytes, $offset, $bytes.Length - $offset)
        if ($n -le 0) { throw 'Bundle truncated' }
        $offset += $n
    }
} finally { $inputStream.Dispose() }
$sha = [Security.Cryptography.SHA256]::Create()
try { $digest = ([BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '').ToLowerInvariant() }
finally { $sha.Dispose() }
if ($digest -cne $BundleSha256) { throw 'Reviewed bundle digest does not match' }

$privateAcl = 'O:BAG:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
$readAce = '(A;OICI;FRFX;;;' + $OperatorSid + ')'
$fileSecurity = New-Object Security.AccessControl.FileSecurity
$fileSecurity.SetSecurityDescriptorSddlForm('O:BAG:BAD:P(A;;FA;;;SY)(A;;FA;;;BA)')
function New-ProtectedDirectory([string]$Path, [string]$Sddl) {
    $security = New-Object Security.AccessControl.DirectorySecurity
    $security.SetSecurityDescriptorSddlForm($Sddl)
    $directory = New-Object IO.DirectoryInfo($Path)
    $directory.Create($security)
}
function Copy-NewFile([string]$Path, [IO.Stream]$InputFile, [long]$Length) {
    $target = New-Object IO.FileStream($Path, [IO.FileMode]::CreateNew,
        [Security.AccessControl.FileSystemRights]::Write, [IO.FileShare]::None, 65536,
        [IO.FileOptions]::SequentialScan, $fileSecurity)
    try {
        $buffer = New-Object byte[] 65536
        $remaining = $Length
        while ($remaining -gt 0) {
            $read = $InputFile.Read($buffer, 0, [int][Math]::Min($remaining, [long]$buffer.Length))
            if ($read -le 0) { throw 'Input ended before its declared length' }
            $target.Write($buffer, 0, $read)
            $remaining -= $read
        }
        if ($InputFile.ReadByte() -ne -1) { throw 'Input exceeded its declared length' }
        $target.Flush($true)
    } finally { $target.Dispose() }
}

Add-Type -AssemblyName System.IO.Compression
$bufferStream = New-Object IO.MemoryStream(,$bytes)
$zip = New-Object IO.Compression.ZipArchive($bufferStream, [IO.Compression.ZipArchiveMode]::Read)
try {
    if ($zip.Entries.Count -gt 200) { throw 'Bundle member limit' }
    $paths = @{}
    $size = [long]0
    foreach ($entry in $zip.Entries) {
        $name = $entry.FullName
        if ($name.Length -gt 175 -or $name -cnotmatch '^(python|app)/[A-Za-z0-9_./-]+\z') { throw 'Invalid bundle member' }
        foreach ($part in $name.Split('/')) {
            if ($part -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]*\z' -or $part.EndsWith('.') -or
                $part.Split('.')[0] -match '^(CON|AUX|NUL|PRN|COM[0-9]|LPT[0-9])\z') {
                throw 'Unsafe bundle member path'
            }
        }
        if ($paths.ContainsKey($name)) { throw 'Duplicate bundle path' }
        $paths.Add($name, $entry)
        $size += $entry.Length
        if ($size -gt 64MB) { throw 'Bundle expansion limit' }
    }
    $required = @('python/python.exe','python/python314.zip','python/python314.dll','python/python314._pth',
        'app/night_shifts/sandbox_broker_installed.py','app/night_shifts/sandbox_broker_protocol.py',
        'app/night_shifts/backends/hyperv_scripts/create.ps1','app/night_shifts/backends/hyperv_scripts/destroy.ps1')
    foreach ($name in $required) { if (-not $paths.ContainsKey($name)) { throw 'Missing required bundle entry' } }
    foreach ($name in $paths.Keys) {
        $parentName = $name
        while ($parentName.Contains('/')) {
            $parentName = $parentName.Substring(0, $parentName.LastIndexOf('/'))
            if ($paths.ContainsKey($parentName)) { throw 'Bundle file and directory collision' }
        }
    }
    function New-Parent([string]$Path) {
        if ($Path -ieq $root -or [IO.Directory]::Exists($Path)) { return }
        New-Parent ([IO.Path]::GetDirectoryName($Path))
        New-ProtectedDirectory $Path $privateAcl
    }
    New-ProtectedDirectory $root ($privateAcl + '(A;;FRFX;;;' + $OperatorSid + ')')
    foreach ($name in ($paths.Keys | Sort-Object)) {
        $target = Join-Path $root ($name.Replace('/', '\'))
        New-Parent ([IO.Path]::GetDirectoryName($target))
        $partStream = $paths[$name].Open()
        try { Copy-NewFile $target $partStream $paths[$name].Length }
        finally { $partStream.Dispose() }
    }
} finally { $zip.Dispose(); $bufferStream.Dispose() }

foreach ($name in @('state','scratch','media','sandboxes')) {
    New-ProtectedDirectory (Join-Path $root $name) $privateAcl
}
New-ProtectedDirectory (Join-Path $root 'receipts') ($privateAcl + $readAce)
# Directory read/traverse and add-file only. Inherit read/write/delete on FILES
# for the atomic rename and operator-side retirement, never delete-child on the inbox.
$requestAcl = $privateAcl + '(A;;0x1200ab;;;' + $OperatorSid + ')(A;OIIO;0x13019f;;;' + $OperatorSid + ')'
New-ProtectedDirectory (Join-Path $root 'requests') $requestAcl
$protectedImage = Join-Path $root 'worker-v2.vhdx'
$imageStream = [IO.File]::Open($WorkerImage, 'Open', 'Read', 'Read')
try {
    if ($imageStream.Length -lt 1 -or $imageStream.Length -gt 8GB) { throw 'Worker image size outside fixed bound' }
    Copy-NewFile $protectedImage $imageStream $imageStream.Length
} finally { $imageStream.Dispose() }
if ((Get-FileHash -LiteralPath $protectedImage -Algorithm SHA256).Hash -ine $imageSha256) {
    throw 'The protected image does not match the pinned worker SHA-256; no task registered'
}

$definition = $scheduler.NewTask(0)
$definition.RegistrationInfo.Description = 'Fixed offline sandbox VM lifecycle broker; no repository, model, or shell actions.'
$definition.Principal.UserId = 'SYSTEM'
$definition.Principal.LogonType = 5
$definition.Principal.RunLevel = 1
$definition.Settings.AllowDemandStart = $true
$definition.Settings.ExecutionTimeLimit = 'PT15M'
$definition.Settings.MultipleInstances = 2  # IgnoreNew. Client wakes the same, idempotently journaled request.
$definition.Settings.StartWhenAvailable = $false
$definition.Settings.DisallowStartIfOnBatteries = $false
$definition.Settings.StopIfGoingOnBatteries = $false
$action = $definition.Actions.Create(0)
$action.Path = Join-Path $root 'python\python.exe'
$action.WorkingDirectory = Join-Path $root 'app'
$action.Arguments = '-I -B -m night_shifts.sandbox_broker_installed'
$taskAcl = 'O:BAG:BAD:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGX;;;' + $OperatorSid + ')'
$registered = $folder.RegisterTaskDefinition($taskName, $definition, 18, 'SYSTEM', $null, 5, $taskAcl)
if ($registered.Path -cne '\AiAgentSandboxBroker') { throw 'Task registration unconfirmed; retain for review' }
@{status='installed'; task=$registered.Path; root=$root; bundle_sha256=$digest;
    image_sha256=$imageSha256; launch_performed=$false} | ConvertTo-Json -Compress
