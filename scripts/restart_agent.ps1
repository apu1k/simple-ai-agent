[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [switch]$NonInteractive,
    [string]$PromoteFromRepo,
    [string]$TargetBranch = 'main',
    [string]$ExpectedBaseOid,
    [string]$TargetCommitOid
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'agent_startup.ps1')
. (Join-Path $PSScriptRoot 'agent_restart.ps1')
$project = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $project

$mutex = $null
$held = $false
$backend = $null
$textual = $null
$tree = @()
$promote = $PSBoundParameters.ContainsKey('TargetCommitOid')
$rollback = $null
try {
    foreach ($name in @('start_backend.ps1', 'start_textual.ps1')) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $name))) {
            throw "Missing local launcher scripts\$name. Install the existing startup stack first."
        }
    }
    Initialize-AgentStartupEnvironment -Project $project
    $mutex = [Threading.Mutex]::new($false, (Get-AgentStartupMutexName -Project $project -Purpose 'restart'))
    try { $held = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) { throw 'Another local restart is already in progress.' }

    if ($promote) {
        if ($ExpectedBaseOid -cnotmatch '\A[a-f0-9]{40}\z' -or $TargetCommitOid -cnotmatch '\A[a-f0-9]{40}\z' -or
            $ExpectedBaseOid -ceq $TargetCommitOid -or -not $TargetBranch -or -not $PromoteFromRepo) {
            throw 'Promotion requires a source checkout, branch and two distinct 40-character commit OIDs.'
        }
        $source = (Resolve-Path -LiteralPath $PromoteFromRepo).ProviderPath
        if ($source -ieq $project) { throw 'Promotion source must differ from the live installation.' }
        Assert-AgentPromotionPreconditions -Project $project -Source $source -Branch $TargetBranch `
            -BaseOid $ExpectedBaseOid -CandidateOid $TargetCommitOid
    }
    elseif ($PSBoundParameters.ContainsKey('PromoteFromRepo') -or $PSBoundParameters.ContainsKey('ExpectedBaseOid') -or
            $PSBoundParameters.ContainsKey('TargetBranch')) {
        throw 'Missing -TargetCommitOid. No restart or promotion was attempted.'
    }

    $backend = Get-AgentRestartTarget -Project $project -Port 8765 -Kind backend
    $textual = Get-AgentRestartTarget -Project $project -Port 8000 -Kind textual
    $status = $null
    if ($backend) {
        $status = Get-AgentRestartStatus
        if ($status.Processing) { throw 'The agent is working. Finish the run before restarting.' }
        Write-Host "Backend verified (PID $($backend.Process.Id)); pending proposals: $($status.PendingCount)."
    }
    else { Write-Host 'Backend is not listening; it will be started.' }
    if ($textual) { Write-Host "Textual Serve verified (PID $($textual.Process.Id))." }
    else { Write-Host 'Textual Serve is not listening; it will be started.' }
    if ($CheckOnly) {
        Write-Host 'Check only: no processes were stopped or started, and the backend was not drained.' -ForegroundColor Green
        return
    }
    if ($NonInteractive) {
        if ($status -and $status.Legacy -and -not $status.Closed) {
            throw 'This legacy backend lacks atomic maintenance drain. Close all clients and run restart_agent.bat to confirm interactively.'
        }
        Write-Host 'Non-interactive restart requested; proceeding with verified maintenance checks.'
    }
    elseif (-not (Confirm-AgentRestart -Status $status)) {
        Write-Host 'Cancelled. Nothing was stopped or drained.'
        return
    }

    # Inspect and retain the UI tree before draining or stopping anything. These
    # are descendants of the exact verified listener, never a name-wide kill.
    if ($textual) {
        $tree = @(Get-AgentRestartTree -Target $textual)
        Assert-AgentRestartTargetCurrent -Target $textual -Port 8000
    }
    elseif ($null -ne (Get-AgentRestartPortOwner -Port 8000)) {
        throw 'A Textual listener appeared during confirmation; inspect and retry.'
    }
    if ($backend) { Enter-AgentRestartDrain -Status $status -Target $backend }
    elseif ($null -ne (Get-AgentRestartPortOwner -Port 8765)) {
        throw 'A backend listener appeared during confirmation; inspect and retry.'
    }

    if ($textual) {
        Assert-AgentRestartTargetCurrent -Target $textual -Port 8000
        Stop-AgentRestartProcesses -Processes $tree
    }
    if ($backend) {
        Assert-AgentRestartTargetCurrent -Target $backend -Port 8765
        # Do not kill backend descendants: separate commands/services are not
        # owned cleanup targets, even when the runtime reports itself idle.
        Stop-AgentRestartProcesses -Processes @($backend.Process)
    }
    Wait-AgentRestartBackendReleased -Project $project
    if ($promote) {
        # All inspected process handles have exited. Only now may we change live Git.
        Assert-AgentPromotionPreconditions -Project $project -Source $source -Branch $TargetBranch `
            -BaseOid $ExpectedBaseOid -CandidateOid $TargetCommitOid
        if (-not (Invoke-AgentPromotionGit -Repo $project -AllowMissing -Arguments @(
            'rev-parse', '--verify', '--quiet', "$TargetCommitOid^{commit}"
        ))) {
            Invoke-AgentPromotionGit -Repo $project -Arguments @(
                'fetch', '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head', '--refmap=', '--', $source, $TargetCommitOid
            ) | Out-Host
        }
        Assert-AgentPromotionHead -Repo $project -ExpectedOid $ExpectedBaseOid -Branch $TargetBranch
        if ($null -ne (Get-AgentRestartPortOwner -Port 8000) -or $null -ne (Get-AgentRestartPortOwner -Port 8765)) {
            throw 'A listener appeared during promotion; the live tree will not be changed.'
        }
        $quotedProject = "'" + $project.Replace("'", "''") + "'"
        $quotedRestart = "'" + $PSCommandPath.Replace("'", "''") + "'"
        # Porcelain omits ignored files (e.g. local settings). Do not overwrite them.
        Invoke-AgentPromotionGit -Repo $project -Arguments @(
            'merge', '--ff-only', '--no-autostash', '--no-overwrite-ignore', $TargetCommitOid
        ) | Out-Host
        $rollback = "git -C $quotedProject reset --hard $ExpectedBaseOid; if (`$LASTEXITCODE -eq 0) { & $quotedRestart }"
        $entry = [ordered]@{
            timestamp = [DateTimeOffset]::UtcNow.ToString('o')
            previous_oid = $ExpectedBaseOid; promoted_oid = $TargetCommitOid; target_branch = $TargetBranch
            source_repo = $source; rollback_command = $rollback
        }
        $promotionLogs = Join-Path $project 'logs'
        [IO.Directory]::CreateDirectory($promotionLogs) | Out-Null
        [IO.File]::AppendAllText((Join-Path $promotionLogs 'runtime-promotions.log'), (($entry | ConvertTo-Json -Compress) + "`n"))
        Assert-AgentPromotionHead -Repo $project -ExpectedOid $TargetCommitOid -Branch $TargetBranch
    }
    Start-AgentRestartLauncher -Project $project -Name backend -Script (Join-Path $PSScriptRoot 'start_backend.ps1')
    Wait-AgentBackendReady -TimeoutSeconds 120
    $replacement = Get-AgentRestartStatus
    if ($status -and $replacement.ServerId -ceq $status.ServerId) {
        throw 'Backend epoch did not change. Refusing to report a successful code reload.'
    }
    # Signal separately managed Sandbox supervisors only on a real reload.
    # They stop claiming jobs and drain their active VMs before exiting.
    $generationDir = Join-Path $project 'logs'
    [IO.Directory]::CreateDirectory($generationDir) | Out-Null
    $generation = Join-Path $generationDir 'runtime-reload.generation'
    $temporary = "$generation.$PID.tmp"
    try {
        [IO.File]::WriteAllText($temporary, [guid]::NewGuid().ToString())
        if ([IO.File]::Exists($generation)) { [IO.File]::Replace($temporary, $generation, [NullString]::Value) }
        else { [IO.File]::Move($temporary, $generation) }
    }
    finally { if ([IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) } }
    if ($null -ne (Get-AgentRestartPortOwner -Port 8000)) {
        throw 'Port 8000 became occupied; a duplicate Textual server will not be started.'
    }
    Start-AgentRestartLauncher -Project $project -Name textual -Script (Join-Path $PSScriptRoot 'start_textual.ps1')
    Wait-AgentRestartTextualReady
    $newTextual = Get-AgentRestartTarget -Project $project -Port 8000 -Kind textual
    if (-not $newTextual) { throw 'Textual listener disappeared during readiness verification.' }
    $newTextual.Process.Dispose()
    Write-Host 'Backend and Textual restarted with the current code. Caddy and Authelia were left untouched.' -ForegroundColor Green
    if ($promote) {
        Write-Host "Promoted and activated $TargetCommitOid. Previous $TargetBranch OID: $ExpectedBaseOid. Remote push: NO."
        Write-Host "Rollback (only after stopping Textual and Backend): $rollback"
    }
    if ($replacement.Durable) {
        Write-Host 'Reopen/refresh your usual browser URL. Saved backend state is recovered automatically; review any recovery notices.'
    }
    else { Write-Host 'Reopen/refresh your usual browser URL, then use \chats to load saved chat history.' }
}
catch {
    $message = $_.Exception.Message
    if ($env:AI_AGENT_TOKEN) { $message = $message.Replace($env:AI_AGENT_TOKEN, '[redacted]') }
    Write-Host "Restart stopped: $message" -ForegroundColor Red
    if ($rollback) {
        Write-Host "Previous $TargetBranch OID: $ExpectedBaseOid. Inspect the live tree and startup logs."
        Write-Host "Rollback (only after stopping Textual and Backend): $rollback" -ForegroundColor Yellow
    }
    Write-Host 'If it stopped midway, the backend may be drained or offline. Inspect logs before retrying; no automatic retry is performed.' -ForegroundColor Yellow
    exit 1
}
finally {
    foreach ($process in $tree) { if (-not $textual -or $process -ne $textual.Process) { $process.Dispose() } }
    if ($textual) { $textual.Process.Dispose() }
    if ($backend) { $backend.Process.Dispose() }
    if ($held) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
