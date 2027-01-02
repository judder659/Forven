# Probe the real supervisor functions with an inert process table. No service
# startup, user profile access, or Windows process/API calls are made here.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
. (Join-Path $repo 'scripts/launcher-services.ps1')
$script:RepoRoot = 'C:\QA Space\Forven'
$script:backendPort = 49001
$script:frontendPort = 49002
$script:signals = @()
$script:replaceOnSecondRead = 0
$script:failures = @()
function Test-Expected { param($Success, [string]$Message) if (-not $Success) { $script:failures += $Message } }
function Test-Row {
    param($Id, $Parent, $Name, $Line, $Time = 1)
    [pscustomobject]@{
        ProcessId=$Id; ParentProcessId=$Parent; Name=$Name; CommandLine=$Line
        CreationDate=([datetime]'2026-01-01T00:00:00Z').AddSeconds($Time)
    }
}
# Use the batch entry point's actual command with cmd's script directory
# expansion. A relative -File path cannot establish checkout ownership.
$batchCommand = Get-Content -LiteralPath (Join-Path $repo 'start_all.bat') |
    Where-Object { $_ -match '^powershell(?:\.exe)?\s+.*-File\s+' }
$supervisorCommand = $batchCommand.Replace('%~dp0', $script:RepoRoot + '\')
Test-Expected ($supervisorCommand.Contains('"' + $script:RepoRoot + '\start_all.ps1"')) 'Batch script paths containing spaces must stay quoted.'
$script:rows = @(
    (Test-Row 49010 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -m forven.api --port 49001' 10)
    (Test-Row 49011 49010 'python.exe' '"C:\Python\python.exe" -m forven.api --port 49001' 11)
    (Test-Row 49012 49011 'python.exe' '"C:\Python\python.exe" -c worker' 12)
    (Test-Row 49013 49010 'python.exe' '"C:\Python\python.exe" unrelated.py' 2)
    (Test-Row 49014 4 'python.exe' '"C:\QA Space\Forven Copy\.venv\Scripts\python.exe" -m forven.api --port 49001')
    (Test-Row 49015 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -m forven bot start')
    (Test-Row 49016 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -c "from forven.bot import run_bot; run_bot()"')
    (Test-Row 49017 4 'python.exe' '"C:\Other\python.exe" -c "from forven.bot import run_bot; run_bot()"')
    (Test-Row 49018 4 'node.exe' 'node "C:\QA Space\Forven\frontend\node_modules\vite\bin\vite.js"')
    (Test-Row 49019 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -c "print(''forven.api:app'')"')
    (Test-Row 49020 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -m forven daemon start')
    (Test-Row 49021 4 'python.exe' '"C:\QA Space\Forven\.venv\Scripts\python.exe" -m forven lab worker')
    (Test-Row 49022 4 'python.exe' '"C:\Other\python.exe" -c "from multiprocessing.spawn import spawn_main"')
    (Test-Row 49023 4 'powershell.exe' $supervisorCommand)
    (Test-Row 49024 4 'powershell.exe' 'powershell.exe -File "C:\QA Space\Forven\watchdog.ps1"')
    (Test-Row 49025 4 'powershell.exe' 'powershell.exe -File ".\start_all.ps1"')
)
function Get-CimInstance {
    param($ClassName, $Filter, $ErrorAction)
    if ($Filter -match '^ProcessId=(\d+)$') {
        $procId = [int]$Matches[1]
        if ($procId -eq $script:replaceOnSecondRead) {
            return Test-Row $procId 4 'python.exe' 'other.py' 90
        }
        return $script:rows | Where-Object ProcessId -eq $procId
    }
    return $script:rows
}
function Stop-Process { param([int]$Id,[switch]$Force,$ErrorAction) $script:signals += $Id }
function Wait-Process { param($Id,$Timeout,$ErrorAction) }
function Get-Process { param($Id,$ErrorAction) return $script:rows | Where-Object ProcessId -eq $Id }
function Get-ListeningProcessIds { param($Port) return $script:listeners }
function Get-ListeningPids { param($Port) return $script:listeners }
function Write-Log { param($Message) }
function Write-WarnMessage { param($Message) }
function Throw-StartAllError { param($Message) throw $Message }
function Start-Sleep { param($Seconds,$Milliseconds) }

foreach ($name in @('launcher.ps1','start_all.ps1','watchdog.ps1','scripts/launcher-control.ps1')) {
    $errorsFound=$null
    $tree=[Management.Automation.Language.Parser]::ParseFile((Join-Path $repo $name),[ref]$null,[ref]$errorsFound)
    if ($errorsFound.Count) { throw "Syntax error in $name" }
    if ($name -notin @('start_all.ps1','watchdog.ps1')) { continue }
    foreach ($definition in $tree.FindAll({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
        if ($definition.Name -in @(
            'Stop-PortListeners','Stop-BackendProcesses','Get-BackendProcessIds','Get-BotProcessIds','Stop-BotProcesses',
            'Stop-OrphanPythonMultiprocessingProcesses','Get-OrphanPythonMultiprocessingProcessIds',
            'Stop-ProcessTree','Get-DescendantProcessIds','Stop-ExistingDaemonProcesses','Get-DaemonProcessIds'
        )) {
            . ([scriptblock]::Create($definition.Extent.Text))
        }
    }
}
$owned = @(Get-LauncherOwnedProcesses -Root $script:RepoRoot)
Test-Expected (@($owned | Where-Object { $_.Id -eq 49023 -and $_.Role -eq 'supervisor' }).Count -eq 1) 'Desktop controls could not identify the batch supervisor.'
Test-Expected ((@($owned.Id | Sort-Object) -join ',') -eq '49010,49011,49012,49015,49016,49018,49020,49021,49023,49024') 'Wrong checkout, stale child, diagnostic command or service roles misidentified.'
$script:listeners = @(49014)
$blocked = $false
try { Stop-PortListeners -Port $backendPort | Out-Null } catch { $blocked = $_.Exception.Message -match 'Cannot confirm' }
Test-Expected $blocked 'Foreign listener did not block restart.'
foreach ($badId in @(0,49018)) {
    $blocked = $false
    try { Stop-BackendProcesses -ListenerPids @($badId) } catch { $blocked = $_.Exception.Message -match 'Cannot confirm' }
    Test-Expected $blocked 'Unverifiable or wrong-role listener did not veto restart.'
}
try { Stop-BackendProcesses -ListenerPids $script:listeners } catch {}
try { Stop-ExistingDaemonProcesses -AdditionalProcessIds @(49010) } catch {}
try { Stop-BotProcesses -ProcessIds @(49017) | Out-Null } catch {}
if (Get-Command Stop-OrphanPythonMultiprocessingProcesses -ErrorAction SilentlyContinue) {
    Stop-OrphanPythonMultiprocessingProcesses
}
Test-Expected ($script:signals.Count -eq 0) "Foreign listeners, recycled lock PIDs, or orphan Python received a signal: $script:signals"
$script:signals=@()
$script:replaceOnSecondRead=49015
Stop-LauncherOwnedProcesses -Root $script:RepoRoot -Roles @('bot')
Test-Expected (($script:signals -join ',') -eq '49016') 'A reused PID was stopped or the verified gateway was missed.'
$script:signals=@()
$script:replaceOnSecondRead=0
Stop-BackendProcesses -ListenerPids @(49011)
Test-Expected (($script:signals -join ',') -eq '49012,49011,49010') "Expected child-first backend shutdown, observed: $script:signals"
$script:signals=@()
Stop-LauncherOwnedProcesses -Root $script:RepoRoot -Roles @('backend','frontend','bot') -TreeRoots @(49010)
Test-Expected (($script:signals -join ',') -eq '49012,49011,49010') "Targeted shutdown crossed service roles: $script:signals"
$script:signals=@()
Stop-LauncherOwnedProcesses -Root $script:RepoRoot -Roles @('watchdog','supervisor') -OnlyIds @(49024)
Test-Expected (($script:signals -join ',') -eq '49024') "Watchdog takeover crossed process boundaries."
if ($script:failures.Count) { throw ($script:failures -join ' ') }
'Launcher ownership checks passed.'
