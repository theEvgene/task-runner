<#
Guard against Playwright silently reusing a server owned by another worktree.
Never kills processes automatically. Exits 0 if free or owned by WorktreePath, 2 if foreign/unverified.
#>
[CmdletBinding()]
param(
    [int]$Port = 8098,
    [string]$WorktreePath = (Get-Location).Path,
    [switch]$Json
)

$ErrorActionPreference = 'Stop'

function ConvertTo-AsciiJson {
    # powershell.exe 5.1 writes redirected stdout in the active OEM code page,
    # so non-ASCII path/listener text would not round-trip to a UTF-8 reader.
    # Escape every non-ASCII UTF-16 code unit to keep this JSON pure ASCII;
    # \uXXXX escapes are valid JSON and decode identically in any code page.
    param([Parameter(Mandatory)][string]$Json)
    $ascii = New-Object System.Text.StringBuilder
    foreach ($character in $Json.ToCharArray()) {
        $code = [int]$character
        if ($code -lt 128) {
            [void]$ascii.Append($character)
        } else {
            [void]$ascii.Append(('\u{0:x4}' -f $code))
        }
    }
    return $ascii.ToString()
}

function Test-CommandLineMatchesWorktree {
    param(
        [string]$Text,
        [Parameter(Mandatory)][string]$ResolvedWorktree
    )
    if ([string]::IsNullOrWhiteSpace($Text)) {
        return $false
    }
    $back = $ResolvedWorktree.Replace('/', '\').TrimEnd('\')
    $fwd = $ResolvedWorktree.Replace('\', '/').TrimEnd('/')
    foreach ($candidate in @($back, $fwd) | Select-Object -Unique) {
        $escaped = [regex]::Escape($candidate)
        $pattern = "(?i)(?:^|[\s`"''=;(,])$escaped(?=$|[\s\\/`"''`;,)])"
        if ($Text -match $pattern) {
            return $true
        }
    }
    return $false
}

function Get-CommandArgsWithoutExe {
    param(
        [string]$CommandLine,
        [string]$ExecutablePath
    )
    if ([string]::IsNullOrWhiteSpace($CommandLine)) {
        return ''
    }
    $trimmed = $CommandLine.TrimStart()
    if (-not [string]::IsNullOrWhiteSpace($ExecutablePath)) {
        $quotedExe = '"' + $ExecutablePath + '"'
        if ($trimmed.StartsWith($quotedExe, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $trimmed.Substring($quotedExe.Length).TrimStart()
        }
        if ($trimmed.StartsWith($ExecutablePath, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $trimmed.Substring($ExecutablePath.Length).TrimStart()
        }
    }
    return $trimmed
}

$resolvedWorktree = [System.IO.Path]::GetFullPath($WorktreePath).TrimEnd('\', '/')
$connections = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)

if ($connections.Count -eq 0) {
    if ($Json) {
        ConvertTo-AsciiJson -Json ([ordered]@{
            status       = 'free'
            port         = $Port
            worktreePath = $resolvedWorktree
            listeners    = @()
        } | ConvertTo-Json -Depth 5)
    } else {
        Write-Output "OK: port $Port is free"
    }
    exit 0
}

$procMap = @{}
foreach ($proc in (Get-CimInstance Win32_Process)) {
    $procMap[[int]$proc.ProcessId] = $proc
}

$pids = @($connections | Select-Object -ExpandProperty OwningProcess -Unique)
$listeners = [System.Collections.Generic.List[object]]::new()
$hasForeign = $false

foreach ($procId in $pids) {
    $proc = $procMap[[int]$procId]
    $name = if ($proc) { [string]$proc.Name } else { '' }
    $parentPid = if ($proc) { [int]$proc.ParentProcessId } else { 0 }
    $cmdLine = if ($proc) { [string]$proc.CommandLine } else { '' }
    $exePath = if ($proc) { [string]$proc.ExecutablePath } else { '' }
    $parentProc = if ($parentPid -gt 0 -and $procMap.ContainsKey($parentPid)) { $procMap[$parentPid] } else { $null }
    $parentCmd = if ($parentProc) { [string]$parentProc.CommandLine } else { '' }
    $argsOnly = Get-CommandArgsWithoutExe -CommandLine $cmdLine -ExecutablePath $exePath

    $owned = $false
    $reason = 'unverified'

    if (Test-CommandLineMatchesWorktree -Text $cmdLine -ResolvedWorktree $resolvedWorktree) {
        $owned = $true
        $reason = 'commandLine'
    } elseif (Test-CommandLineMatchesWorktree -Text $exePath -ResolvedWorktree $resolvedWorktree) {
        $owned = $true
        $reason = 'executablePath'
    } elseif (-not ($argsOnly -match '(?i)(?:[a-z]:\\|\\\\)') -and (Test-CommandLineMatchesWorktree -Text $parentCmd -ResolvedWorktree $resolvedWorktree)) {
        $owned = $true
        $reason = 'parentCommandLine'
    } elseif (Test-CommandLineMatchesWorktree -Text $parentCmd -ResolvedWorktree $resolvedWorktree) {
        $owned = $false
        $reason = 'childPathMismatch'
    }

    if (-not $owned) {
        $hasForeign = $true
    }

    $listeners.Add([ordered]@{
        pid               = [int]$procId
        parentPid         = $parentPid
        name              = $name
        executablePath    = $exePath
        commandLine       = $cmdLine
        parentCommandLine = $parentCmd
        ownedByWorktree   = $owned
        matchReason       = $reason
    })
}

if (-not $hasForeign) {
    if ($Json) {
        ConvertTo-AsciiJson -Json ([ordered]@{
            status       = 'owned'
            port         = $Port
            worktreePath = $resolvedWorktree
            listeners    = $listeners
        } | ConvertTo-Json -Depth 5)
    } else {
        $pidList = ($listeners | ForEach-Object { $_.pid }) -join ', '
        Write-Output "OK: port $Port is owned by current worktree '$resolvedWorktree' (PIDs: $pidList)"
    }
    exit 0
}

if ($Json) {
    ConvertTo-AsciiJson -Json ([ordered]@{
        status       = 'blocked'
        port         = $Port
        worktreePath = $resolvedWorktree
        listeners    = $listeners
    } | ConvertTo-Json -Depth 5)
} else {
    Write-Output "BLOCKED: port $Port is occupied by foreign/unverified process (expected worktree: $resolvedWorktree):"
    foreach ($entry in $listeners) {
        if (-not $entry.ownedByWorktree) {
            Write-Output "  PID=$($entry.pid) Name=$($entry.name) CommandLine=$($entry.commandLine)"
        }
    }
    Write-Output "NOTE: playwright.config.ts uses reuseExistingServer: true; running Playwright now would silently reuse that foreign server instead of serving '$resolvedWorktree'. Inspect or stop the foreign process manually if appropriate."
}
exit 2