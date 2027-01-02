# Shared by the desktop launcher and both existing supervisors. No side effects on import.
$script:ForvenStartupGraceSeconds = 2100

function Test-LauncherServiceEnabled {
    param([string]$Root, [string]$Service = 'all')
    if (Test-Path -LiteralPath (Join-Path $Root '.tmp/launcher.all.stopped')) { return $false }
    return -not (Test-Path -LiteralPath (Join-Path $Root ".tmp/launcher.$Service.stopped"))
}

function Get-LauncherProcessRole {
    param([string]$CommandLine, [string]$ProcessName = '')
    # Match an actual entry point, not its name embedded in a diagnostic
    # command, another program's argument or a similarly named directory.
    $executable = '^\s*(?:"[^"]+"|\S+)\s+'
    if (-not $ProcessName -or $ProcessName -match '^(?:powershell|pwsh)\.exe$') {
        if ($CommandLine -match '(?:^|\s)-File\s+"?[^"\r\n]*[\\/]start_all\.ps1(?:["\s]|$)') { return 'supervisor' }
        if ($CommandLine -match '(?:^|\s)-File\s+"?[^"\r\n]*[\\/]watchdog\.ps1(?:["\s]|$)') { return 'watchdog' }
    }
    if (-not $ProcessName -or $ProcessName -eq 'node.exe') {
        if ($CommandLine -match ($executable + '"?[^"\r\n]*[\\/]vite[\\/]bin[\\/]vite\.(?:js|mjs)(?:["\s]|$)')) { return 'frontend' }
    }
    if ($ProcessName -and $ProcessName -notmatch '^pythonw?\.exe$') { return '' }
    if ($CommandLine -match ($executable + '-m\s+forven\.api(?:\s|$)')) { return 'backend' }
    if ($CommandLine -match ($executable + '-m\s+uvicorn\s+.*?\bforven\.api:app(?:\s|$)')) { return 'backend' }
    if ($CommandLine -match ($executable + '-m\s+forven(?:\.cli)?\s+(daemon|bot)\s+start(?:\s|$)')) { return $Matches[1].ToLowerInvariant() }
    if ($CommandLine -match ($executable + '-m\s+forven\s+lab\s+worker(?:\s|$)')) { return 'lab' }
    if ($CommandLine -match ($executable + '-c\s+"?from forven\.bot import run_bot;\s*run_bot\(\)"?\s*$')) { return 'bot' }
    return ''
}

function Get-LauncherOwnedProcesses {
    param([string]$Root, [object[]]$Snapshot)
    # Require a complete path boundary. "forven-upgrade" is NOT "forven".
    if ([string]::IsNullOrWhiteSpace($Root)) { throw 'Cannot verify the Forven installation path.' }
    $rootPattern = '(?:^|["\s])' + [regex]::Escape($Root.TrimEnd('\','/')) + '(?:[\\/"]|$)'
    if ($null -eq $Snapshot) { $Snapshot = @(Get-CimInstance Win32_Process -ErrorAction Stop) }
    $owned = @{}
    foreach ($proc in $Snapshot) {
        $cmd = [string]$proc.CommandLine
        $processName = if ($proc.PSObject.Properties['Name']) { [string]$proc.Name } else { '' }
        $role = Get-LauncherProcessRole $cmd $processName
        if ($role -and $cmd -match $rootPattern -and $proc.CreationDate) {
            $owned[[int]$proc.ProcessId] = [pscustomobject]@{ Id=[int]$proc.ProcessId; Role=$role; Created=$proc.CreationDate; Parent=[int]$proc.ParentProcessId; ServiceProcess=$true }
        }
    }
    # Include Python's system-interpreter child and worker descendants, but never
    # infer ownership from a shared interpreter name or a listening port alone.
    do {
        $added = $false
        foreach ($proc in $Snapshot) {
            $id = [int]$proc.ProcessId
            $parent = [int]$proc.ParentProcessId
            if (-not $owned.ContainsKey($id) -and $owned.ContainsKey($parent)) {
                # Windows keeps the numeric parent ID after it exits. A
                # replacement process cannot own children born before it.
                if (-not $proc.CreationDate -or $proc.CreationDate -lt $owned[$parent].Created) { continue }
                $parentRole = $owned[$parent].Role
                if ($parentRole -in @('supervisor','watchdog')) {
                    $childName = if ($proc.PSObject.Properties['Name']) { [string]$proc.Name } else { '' }
                    $parentRole = Get-LauncherProcessRole ([string]$proc.CommandLine) $childName
                    if (-not $parentRole) { $parentRole = 'bootstrap' }
                }
                $owned[$id] = [pscustomobject]@{ Id=$id; Role=$parentRole; Created=$proc.CreationDate; Parent=$parent; ServiceProcess=((Get-LauncherProcessRole ([string]$proc.CommandLine)) -eq $parentRole) }
                $added = $true
            }
        }
    } while ($added)
    return @($owned.Values)
}

function Assert-LauncherProcessIds {
    param([string]$Root, [string[]]$Roles, [int[]]$ProcessIds, [object[]]$Owned)
    if ($null -eq $ProcessIds -or $ProcessIds.Count -eq 0) { return }
    if ($null -eq $Owned) { $Owned = @(Get-LauncherOwnedProcesses -Root $Root) }
    $allowed = @($Owned | Where-Object { $_.Role -in $Roles -and $_.Created } | ForEach-Object { $_.Id })
    foreach ($procId in $ProcessIds) {
        if ($procId -eq $PID -or $procId -notin $allowed) {
            throw "Cannot confirm that PID $procId belongs to this Forven installation ($($Roles -join ', ')). Check the service owner and selected ports before retrying."
        }
    }
}

function Stop-LauncherOwnedProcesses {
    param([string]$Root, [string[]]$Roles, [int[]]$RequiredIds, [int[]]$OnlyIds, [int[]]$TreeRoots)
    $targets = @(Get-LauncherOwnedProcesses -Root $Root | Where-Object { $_.Role -in $Roles })
    # A PID file or port match may veto a stop but never authorizes one.
    Assert-LauncherProcessIds -Root $Root -Roles $Roles -ProcessIds $RequiredIds -Owned $targets
    if ($PSBoundParameters.ContainsKey('OnlyIds')) {
        Assert-LauncherProcessIds -Root $Root -Roles $Roles -ProcessIds $OnlyIds -Owned $targets
        $targets = @($targets | Where-Object { $_.Id -in $OnlyIds })
    }
    if ($PSBoundParameters.ContainsKey('TreeRoots')) {
        Assert-LauncherProcessIds -Root $Root -Roles $Roles -ProcessIds $TreeRoots -Owned $targets
        $roots = @($TreeRoots)
        do {
            $previousCount = $roots.Count
            foreach ($entry in $targets) {
                if ($entry.Parent -in $roots -and $entry.Id -notin $roots -and $entry.Created -ge ($targets | Where-Object Id -eq $entry.Parent).Created) {
                    $roots += $entry.Id
                }
            }
        } while ($roots.Count -gt $previousCount)
        $targets = @($targets | Where-Object { $_.Id -in $roots })
    }
    # Stop descendants before their parents. Verify creation time against PID reuse.
    while ($targets.Count) {
        $parents = @($targets | ForEach-Object { $_.Parent })
        $leaves = @($targets | Where-Object { $_.Id -notin $parents })
        if (-not $leaves.Count) { throw 'Unable to resolve the Forven process tree.' }
        foreach ($target in $leaves) {
            $current = Get-CimInstance Win32_Process -Filter "ProcessId=$($target.Id)" -ErrorAction Stop
            if ($current -and $target.Id -ne $PID -and $current.CreationDate -eq $target.Created) {
                Stop-Process -Id $target.Id -Force -ErrorAction Stop
                Wait-Process -Id $target.Id -Timeout 10 -ErrorAction SilentlyContinue
            }
        }
        $leafIds = @($leaves | ForEach-Object { $_.Id })
        $targets = @($targets | Where-Object { $_.Id -notin $leafIds })
    }
}

function Assert-LauncherHome {
    param([string]$HomePath)
    try {
        [void][IO.Directory]::CreateDirectory($HomePath)
        # Never overwrite the contents of a fixed-name file or fall back to
        # a new profile with different positions and risk settings.
        $probePath = Join-Path $HomePath ('.forven-access-' + [guid]::NewGuid())
        $stream = [IO.FileStream]::new($probePath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write,
            [IO.FileShare]::None, 4096, [IO.FileOptions]::DeleteOnClose)
        try { $stream.WriteByte(1); $stream.Flush() } finally { $stream.Dispose() }
    } catch {
        throw 'Cannot write to FORVEN_HOME. Check the selected profile, free space and permissions before starting. No other profile was selected.'
    }
}

function Assert-LauncherPorts {
    param([int]$Backend, [int]$Frontend)
    if ($Backend -lt 1 -or $Backend -gt 65535 -or $Frontend -lt 1 -or $Frontend -gt 65535 -or $Backend -eq $Frontend) {
        throw 'Select two different service ports between 1 and 65535.'
    }
}

function Get-LauncherProbeHost {
    # The desktop controller can show status before a venv is installed.
    $address = if (-not [string]::IsNullOrWhiteSpace($env:FORVEN_BIND_HOST)) {
        $env:FORVEN_BIND_HOST.Trim()
    } elseif (-not [string]::IsNullOrWhiteSpace($env:FORVEN_HOST)) {
        $env:FORVEN_HOST.Trim()
    } else { '127.0.0.1' }
    if ($address -eq 'localhost') { return '127.0.0.1' }
    $ip = $null
    if ([Net.IPAddress]::TryParse($address, [ref]$ip)) {
        if ($ip.Equals([Net.IPAddress]::Any)) { return '127.0.0.1' }
        if ($ip.Equals([Net.IPAddress]::IPv6Any)) { return '[::1]' }
        if ($ip.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) { return "[$ip]" }
        return $ip.ToString()
    }
    if ($address -notmatch '^[A-Za-z0-9][A-Za-z0-9.-]*$') { throw 'Check FORVEN_BIND_HOST before opening the dashboard.' }
    return $address
}

function Set-LauncherBind {
    param([string]$Python, [int]$BackendPort)
    # Use the same frozen listener and client address as the Unix supervisor.
    $addresses = & $Python -m forven.launcher_bind $BackendPort
    if ($LASTEXITCODE -ne 0 -or @($addresses).Count -ne 1 -or $addresses -notmatch '^([^ ]+) ([^ ]+)$') {
        throw 'Check FORVEN_BIND_HOST and the dashboard API origin. No service was started.'
    }
    $env:FORVEN_BIND_HOST = $Matches[1]
    $probe = $Matches[2]
    if ([string]::IsNullOrWhiteSpace($env:FORVEN_CLIENT_BASE)) {
        $env:FORVEN_CLIENT_BASE = "http://${probe}:$BackendPort"
    }
    return $probe
}

function Assert-LauncherApiConfiguration {
    param([string]$Python)
    & $Python -c "from forven.api_security import assert_auth_keys_configured; assert_auth_keys_configured()" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'API settings blocked startup. Check FORVEN_BIND_HOST and both API keys before retrying.'
    }
}

function Initialize-LauncherDatabase {
    param([string]$Python)
    # Strict CLI startup also detects a named migration that recorded a
    # failure and returned without raising. No service may use that schema.
    & $Python -m forven db init | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'Database startup failed. Check profile permissions, free space and the migration log before retrying.'
    }
}
