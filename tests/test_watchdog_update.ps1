# Run the actual update decision with inert process, health and Python probes.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$path = Join-Path $repo 'watchdog.ps1'
$watchdog = Get-Content -LiteralPath $path -Raw
$parsed = [Management.Automation.Language.Parser]::ParseFile($path,[ref]$null,[ref]$null)
foreach ($def in $parsed.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    if ($def.Name -in @('Assert-WatchdogBackendDependencies','Ensure-WatchdogFrontend','Wait-WatchdogFrontend')) {
        . ([scriptblock]::Create($def.Extent.Text))
    }
}
$begin = $watchdog.IndexOf('# --- Restart sentinel')
$end = $watchdog.IndexOf('# --- Check Bot ---', $begin)
$decision = [scriptblock]::Create($watchdog.Substring($begin, $end-$begin))

function Assert-UpdateCase { param($Condition,$Message) if (-not $Condition) { throw $Message } }
function Invoke-FakePython {
    $command = $args -join ' '
    $script:events += $command
    $global:LASTEXITCODE = switch ($command) {
        '-m forven.preflight' {
            $script:preflightCount += 1
            [int]($mode -in @('invalid-python','invalid-python-serving') -or
                ($mode -eq 'bad-recheck' -and $script:preflightCount -eq 2))
        }
        '-m forven.frontend_deps check' { 3 }
        '-m forven.frontend_deps prepare' { [int]($mode -eq 'bad-prepare') }
        '-m forven.frontend_deps activate' { [int]($mode -eq 'bad-activation') }
        default { throw "Unexpected Python command: $command" }
    }
}
function Test-LauncherServiceEnabled { param($Root,$Service) return $true }
function Assert-LauncherApiConfiguration { param($Python) }
function Assert-LauncherProcessIds { param($Root,$Roles,$ProcessIds) }
function Get-ListeningPids {
    param($Port)
    if ($Port -eq $BackendPort -and $script:backendReady) { return 41002 }
    if ($Port -eq $FrontendPort -and $script:dashboardReady) { return 41003 }
}
function Stop-LauncherOwnedProcesses {
    param($Root,$Roles,$RequiredIds)
    Assert-UpdateCase ($Roles -eq 'frontend' -and $RequiredIds -eq 41003) 'Unexpected process stop.'
    $script:dashboardReady = $false
    $script:events += 'stop-dashboard'
}
function Get-Command { param($Name,$ErrorAction) return [pscustomobject]@{Source='fake-node'} }
function Write-Log { param($Message) $script:events += $Message }
function Start-Sleep { param($Seconds) }
function Get-RuntimeHealthSnapshot { param($PythonPath) }
function Get-SnapshotValue { param($Snapshot,$Key) }
function Resolve-SchedulerStallReason { param($Health,$ThresholdSeconds) }
function Resolve-SchedulerStallAction { param($RuntimeOwner,$StallReason,$StallCycles,$StallLimit,$BackendHealthy,$CriticalLiveScannerOverdue) }
function Test-HttpHealthy { param($Url) if ($Url -eq $HealthUrl) { return $script:backendReady }; return $script:dashboardReady }
function Get-BackendProcessIds {}
function Stop-BackendProcesses { param($ListenerPids) $script:backendReady=$false; $script:events += 'stop-backend' }
function Initialize-LauncherDatabase { param($Python) $script:events += 'initialize' }
function Move-LogAside { param($Path,$Keep) }
function Start-Process {
    param($FilePath,$ArgumentList,$WorkingDirectory,$RedirectStandardOutput,$RedirectStandardError,$WindowStyle,[switch]$PassThru)
    if ($FilePath -eq 'fake-node') {
        $script:dashboardReady = $mode -ne 'bad-dashboard'
        $script:events += 'start-dashboard'
        return [pscustomobject]@{Id=41003;HasExited=(-not $script:dashboardReady)}
    }
    $script:events += 'start-backend'
    return [pscustomobject]@{Id=41004;HasExited=$false}
}

$RepoRoot = Join-Path ([IO.Path]::GetTempPath()) ('forven-watchdog-update-' + [guid]::NewGuid())
$logRoot = Join-Path $RepoRoot '.tmp'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$python='Invoke-FakePython'
$ProbeHost='127.0.0.1'; $FrontendHost='127.0.0.1'; $HealthUrl='mock-backend'
$BackendPort=49271; $FrontendPort=49272; $LogRetainCount=10
$SchedulerStallThresholdSeconds=1800; $SchedulerStallCycleLimit=5
try {
    foreach ($mode in @('starting','bad-prepare','bad-activation','bad-dashboard','invalid-python','invalid-python-serving','bad-recheck')) {
        $script:events=@()
        $script:preflightCount=0
        $script:backendReady=$mode -ne 'invalid-python'
        $script:dashboardReady=$true
        $restarted=@()
        Set-Content -LiteralPath (Join-Path $logRoot 'restart.request') 'approved update'
        $failure = $null
        try { & $decision } catch { $failure = $_.Exception.Message }
        $eventsText = $script:events -join ' '
        Assert-UpdateCase ($script:events[0] -eq '-m forven.preflight') "Missing initial preflight in $mode."
        if ($mode -eq 'starting') {
            $actions = @($script:events | Where-Object { $_ -match '^-m |^(start|stop)-(dashboard|backend)$|^initialize$' })
            $expected = @(
                '-m forven.preflight','-m forven.frontend_deps check','-m forven.frontend_deps prepare',
                'stop-dashboard','-m forven.frontend_deps activate','start-dashboard',
                '-m forven.preflight','stop-backend','initialize','start-backend'
            )
            Assert-UpdateCase (($actions -join '|') -eq ($expected -join '|')) "Unexpected update order: $eventsText"
            Assert-UpdateCase ($eventsText -match 'start-backend.*Waiting for the backend') 'The backend startup wait was skipped.'
            Assert-UpdateCase $script:dashboardReady 'The dashboard was not restored.'
        } else {
            Assert-UpdateCase ($eventsText -notmatch 'stop-backend|initialize|start-backend') "Replacement backend was attempted after $mode."
            if ($mode -in @('invalid-python','bad-recheck')) {
                Assert-UpdateCase ($script:preflightCount -eq 2 -and $failure -match 'dependencies require maintenance') "Recovery bypassed preflight in $mode."
            } else {
                Assert-UpdateCase ($eventsText -match 'Update restart deferred') "The failure $mode was not reported."
            }
            if ($mode -in @('invalid-python','invalid-python-serving')) {
                Assert-UpdateCase ($eventsText -notmatch 'frontend_deps|stop-dashboard') 'Dashboard changes ran after Python preflight failed.'
            } elseif ($mode -eq 'bad-recheck') {
                Assert-UpdateCase ($eventsText -match 'start-dashboard.*-m forven\.preflight' -and $script:backendReady) 'Recheck failed to protect the incumbent backend.'
            } elseif ($mode -eq 'bad-prepare') {
                Assert-UpdateCase ($eventsText -notmatch 'stop-dashboard') 'Removed the incumbent dashboard before preparation succeeded.'
            } elseif ($mode -eq 'bad-activation') {
                Assert-UpdateCase ($eventsText -match 'stop-dashboard.*start-dashboard') 'Did not attempt dashboard recovery after activation failed.'
            }
        }
    }
} finally {
    Remove-Item -LiteralPath $RepoRoot -Recurse -Force
}
'Watchdog update and recovery checks passed.'
