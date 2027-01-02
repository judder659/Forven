# Run only the real bootstrap prefix in an inert checkout with a space in its path.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$source = Get-Content -LiteralPath (Join-Path $root 'start_all.ps1') -Raw
$end = $source.IndexOf('$script:WatchdogOwnerLockStream = $null')
if ($end -lt 0) { throw 'Could not isolate the launcher entry point.' }
$prefix = $source.Substring(0, $end)
$shell = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('Forven QA ' + [guid]::NewGuid())
$entry = Join-Path $fixture 'start_all.ps1'
$before = @'
$env:FORVEN_TEST_DEPTH = 1 + [int]$env:FORVEN_TEST_DEPTH
if ([int]$env:FORVEN_TEST_DEPTH -gt 2) { throw 'Recursive handoff' }
if ($env:FORVEN_TEST_DEPTH -eq '1') {
    $env:START_DAEMON = '0'
    $PSNativeCommandUseErrorActionPreference = $true
}
'@
$standIn = @'
[pscustomobject]@{
    depth = [int]$env:FORVEN_TEST_DEPTH
    daemon = $env:START_DAEMON
    exe = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    command = [Environment]::GetCommandLineArgs()
} | ConvertTo-Json -Compress
if (-not $MyInvocation.ScriptName) { exit 37 }
'@
New-Item -ItemType Directory -Path (Join-Path $fixture 'scripts'), (Join-Path $fixture '.tmp') | Out-Null
Push-Location -LiteralPath $fixture
try {
    Copy-Item -LiteralPath (Join-Path $root 'scripts/launcher-services.ps1') -Destination ./scripts
    Set-Content -LiteralPath $entry -Value @($before, $prefix, $standIn)
    foreach ($file in @('.\start_all.ps1', $entry)) {
        $output = & $shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $file 'one argument'
        if ($LASTEXITCODE -ne 37) { throw "Lost the supervisor exit code for $file" }
        $report = $output | ConvertFrom-Json
        $expectedDepth = if ($file -eq $entry) { 1 } else { 2 }
        if ($report.depth -ne $expectedDepth -or $report.daemon -ne '0' -or $report.exe -ne $shell) {
            throw "Unexpected handoff, executable or environment for $file"
        }
        if ($report.command[-3] -ne '-File' -or $report.command[-2] -ne $entry -or $report.command[-1] -ne 'one argument') {
            throw 'Expected the absolute supervisor path and original arguments.'
        }
    }
    foreach ($call in @('. .\start_all.ps1', '& .\start_all.ps1')) {
        Set-Content -LiteralPath ./caller.ps1 -Value @($call, 'exit 23')
        $output = & $shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ./caller.ps1 -File .\start_all.ps1
        if ($LASTEXITCODE -ne 23 -or ($output | ConvertFrom-Json).depth -ne 1) { throw 'A calling script was relaunched.' }
    }
    Set-Content -LiteralPath ./.tmp/launcher.all.stopped -Value 'intentional stop'
    $output = & $shell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File .\start_all.ps1
    if ($LASTEXITCODE -ne 0 -or $output -or -not (Test-Path ./.tmp/launcher.all.stopped)) { throw 'Stop intent lost.' }
    'Relative supervisor handoff checks passed.'
} finally {
    Pop-Location
    Remove-Item -LiteralPath $fixture -Recurse -Force
}
