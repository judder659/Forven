# Disposable storage and fake python entry points. No supervisor is started.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
. (Join-Path $repo 'scripts/launcher-services.ps1')
function Test-Check { param($Success, [string]$Message) if (-not $Success) { throw $Message } }
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('forven-home-test-' + [guid]::NewGuid())
New-Item -ItemType Directory -Path $fixture -Force | Out-Null
$oldProbe = Join-Path $fixture '.forven_write_probe'
try {
    Set-Content -LiteralPath $oldProbe -Value 'operator file'
    Assert-LauncherHome -HomePath $fixture
    Test-Check ((Get-Content -LiteralPath $oldProbe) -eq 'operator file') 'A fixed-name file was overwritten.'
    Test-Check (@(Get-ChildItem -LiteralPath $fixture -Force).Count -eq 1) 'The write probe was not cleaned up.'
    $blocked=$false
    try { Assert-LauncherHome -HomePath $oldProbe } catch { $blocked=$_.Exception.Message -match 'FORVEN_HOME' }
    Test-Check $blocked 'An unusable profile must not fall back to a new database.'
} finally {
    Remove-Item -LiteralPath $oldProbe -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $fixture -Force -ErrorAction Stop
}
foreach ($ports in @(@(49001,49001),@(0,49002),@(49001,65536))) {
    $blocked=$false
    try { Assert-LauncherPorts -Backend $ports[0] -Frontend $ports[1] } catch { $blocked=$_.Exception.Message -match 'port' }
    Test-Check $blocked 'Invalid or colliding service ports were accepted.'
}
Assert-LauncherPorts -Backend 49001 -Frontend 49002
function Invoke-TestPython {
    $command = $args -join ' '
    if ($command -match 'assert_auth_keys_configured\(\)') { $script:probe='auth' }
    elseif ($command -eq '-m forven db init') { $script:probe='schema' }
    else { throw 'Unexpected bootstrap probe.' }
    $script:probes += $script:probe
    $global:LASTEXITCODE = [int]($script:failed -eq $script:probe)
}
foreach ($script:failed in @('auth','schema','none')) {
    $script:probes=@()
    $blocked=$false
    try {
        Assert-LauncherApiConfiguration -Python Invoke-TestPython
        Initialize-LauncherDatabase -Python Invoke-TestPython
        $script:probes += 'would_start'
    } catch { $blocked=$true }
    $expected = switch ($script:failed) {
        auth {'auth'}
        schema {'auth,schema'}
        none {'auth,schema,would_start'}
    }
    Test-Check (($script:probes -join ',') -eq $expected) "Unexpected startup order on $script:failed."
    Test-Check ($blocked -eq ($script:failed -ne 'none')) 'Runtime bootstrap ignored a failed guard.'
}
$source = Get-Content -LiteralPath (Join-Path $repo 'start_all.ps1') -Raw
$watchdog = Get-Content -LiteralPath (Join-Path $repo 'watchdog.ps1') -Raw
Test-Check ($source -notmatch '\$fallbackHome|from forven.db import init_db;') 'Constructor can bypass the strict startup guard.'
foreach ($scriptSource in @($source,$watchdog)) {
    Test-Check ($scriptSource -match 'Assert-LauncherHome -HomePath \$env:FORVEN_HOME') 'Profile writeability guard is missing.'
    Test-Check ($scriptSource -match 'Assert-LauncherApiConfiguration -Python \$python') 'Launch authentication check is missing.'
    Test-Check ($scriptSource -match 'Initialize-LauncherDatabase -Python \$python') 'Runtime migration check is missing.'
}
'Launcher bootstrap checks passed.'
# Fake the dependency-free resolver. Its Python tests exercise real env parsing.
function Invoke-TestBind {
    Test-Check (($args -join ' ') -eq '-m forven.launcher_bind 49200') 'Unexpected bind probe.'
    $global:LASTEXITCODE = $script:exitCode
    if ($script:reply) { return $script:reply }
}
$saveBind=$env:FORVEN_BIND_HOST
$saveAlias=$env:FORVEN_HOST
$saveOrigin=$env:FORVEN_CLIENT_BASE
try {
    foreach ($case in @(
        @('localhost', '127.0.0.1', '127.0.0.1'), @('127.0.0.2','127.0.0.2','127.0.0.2'),
        @('::1','::1','[::1]'), @('[::1]','::1','[::1]'), @('::','::','[::1]'),
        @('0.0.0.0','0.0.0.0','127.0.0.1'), @('192.0.2.11','192.0.2.11','192.0.2.11')
    )) {
        $env:FORVEN_HOST='0.0.0.0'
        $env:FORVEN_BIND_HOST=$case[0]
        $env:FORVEN_CLIENT_BASE=$null
        Test-Check ((Get-LauncherProbeHost) -eq $case[2]) 'Wrong desktop controller probe address.'
        $script:exitCode=0
        $script:reply=$case[1]+' '+$case[2]
        $probe = Set-LauncherBind -Python Invoke-TestBind -BackendPort 49200
        Test-Check ($probe -eq $case[2]) 'Supervisor lost the client address.'
        Test-Check ($env:FORVEN_BIND_HOST -eq $case[1]) 'Wrong listener address inherited by API or dashboard.'
        Test-Check ($env:FORVEN_CLIENT_BASE -eq "http://${probe}:49200") 'Proxy target differs from API health probe.'
    }
    foreach ($case in @(@(1,'127.0.0.1 127.0.0.1'),@(0,''),@(0,'127.0.0.1'))) {
        $script:exitCode=$case[0]
        $script:reply=$case[1]
        $blocked=$false
        try { Set-LauncherBind -Python Invoke-TestBind -BackendPort 49200 } catch { $blocked=$_.Exception.Message -match 'FORVEN_BIND_HOST' }
        Test-Check $blocked 'A failed or malformed address probe must abort startup.'
    }
} finally {
    $env:FORVEN_BIND_HOST=$saveBind
    $env:FORVEN_HOST=$saveAlias
    $env:FORVEN_CLIENT_BASE=$saveOrigin
}
'Launcher address checks passed.'

& (Join-Path $PSScriptRoot 'test_watchdog_update.ps1')
