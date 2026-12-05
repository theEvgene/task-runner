<#
Attach or populate a local node_modules cache junction for a worktree.
Never runs npm install on top of an existing shared junction.
#>
[CmdletBinding()]
param(
    [string]$WorktreePath = (Get-Location).Path,
    [string]$CacheRoot = (Join-Path $env:USERPROFILE '.cache\l-loans-ui-deps'),
    [string]$NpmCacheDir = '',
    # The npm lockfile this run must prove: the same file npm selects in the
    # worktree. npm-shrinkwrap.json is supported because npm ci reads it.
    [ValidateSet('package-lock.json', 'npm-shrinkwrap.json')]
    [string]$LockfileName = 'package-lock.json',
    [switch]$NoOnlineInstall,
    [switch]$OfflineOnly,
    [switch]$VerifyOnly,
    [string]$Receipt = '',
    [int]$RegistryTimeoutSec = 3
)

$ErrorActionPreference = 'Stop'

function Get-LockfileSha256 {
    param([Parameter(Mandatory)][string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToUpperInvariant()
}

function New-DirectoryJunction {
    param(
        [Parameter(Mandatory)][string]$LinkPath,
        [Parameter(Mandatory)][string]$TargetPath
    )
    $cmdLine = "mklink /J `"$LinkPath`" `"$TargetPath`""
    $out = & cmd.exe /d /c $cmdLine 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create junction '$LinkPath' -> '$TargetPath': $($out -join ' ')"
    }
}

function Get-NpmrcConfig {
    param([string]$NpmrcPath)
    $result = @{
        Registry  = $null
        StrictSsl = $true
    }
    if (-not (Test-Path -LiteralPath $NpmrcPath -PathType Leaf)) {
        return $result
    }
    foreach ($line in (Get-Content -LiteralPath $NpmrcPath -Encoding UTF8)) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#') -or $trimmed.StartsWith(';')) {
            continue
        }
        if ($trimmed -match '^registry\s*=\s*(.+)$') {
            $result.Registry = $Matches[1].Trim().Trim('"', "'")
        } elseif ($trimmed -match '^strict-ssl\s*=\s*(.+)$') {
            $val = $Matches[1].Trim().ToLowerInvariant()
            $result.StrictSsl = ($val -ne 'false' -and $val -ne '0')
        }
    }
    return $result
}

function Test-RegistryReachable {
    param(
        [Parameter(Mandatory)][string]$Url,
        [int]$TimeoutSec = 3,
        [bool]$StrictSsl = $true
    )
    $prevCallback = [System.Net.ServicePointManager]::ServerCertificateValidationCallback
    try {
        if (-not $StrictSsl) {
            [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
        }
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = 'HEAD'
        $req.Timeout = $TimeoutSec * 1000
        $req.ReadWriteTimeout = $TimeoutSec * 1000
        $req.AllowAutoRedirect = $true
        $resp = $req.GetResponse()
        $resp.Close()
        return $true
    } catch [System.Net.WebException] {
        if ($null -ne $_.Exception.Response) {
            $_.Exception.Response.Close()
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        [System.Net.ServicePointManager]::ServerCertificateValidationCallback = $prevCallback
    }
}

function Write-Utf8NoBom {
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$Content
    )
    $utf8NoBom = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Write-Receipt {
    param([Parameter(Mandatory)][hashtable]$Data)
    if (-not $Receipt) { return }
    $parent = Split-Path -Parent $Receipt
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $json = ($Data | ConvertTo-Json -Depth 6 -Compress)
    Write-Utf8NoBom -Path $Receipt -Content ($json + "`n")
    Write-Output $json
}

function Invoke-OfflineNpmCi {
    param([Parameter(Mandatory)][string]$StageDir)
    # No .npmrc is copied into the staging directory and the offline command
    # cannot fetch, so credentials never travel with the restored cache.
    $npm = Get-Command npm -CommandType Application -ErrorAction Stop | Select-Object -First 1
    Push-Location $StageDir
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # --userconfig points at a non-existent staging file so the operator's
        # own .npmrc (registry auth) is never read for an offline install.
        # npm writes its diagnostics to stderr; under Stop those lines would
        # terminate the script before the verdict and receipt are written, so
        # the failure stays data: LASTEXITCODE decides the verdict.
        & $npm.Source ci --offline --no-audit --no-fund --ignore-scripts=false `
            --userconfig (Join-Path $StageDir 'npmrc-disabled') --cache $NpmCacheDir 2>&1 | Out-Null
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
        Pop-Location
    }
}

function Copy-LockInputs {
    param([Parameter(Mandatory)][string]$StageDir)
    # The selected lock travels under its own name, so npm's lockfile
    # precedence in the disposable copy selects exactly the content whose
    # hash this run proves.
    Copy-Item -LiteralPath (Join-Path $resolvedWorktree 'package.json') -Destination (Join-Path $StageDir 'package.json') -Force
    Copy-Item -LiteralPath $lockfilePath -Destination (Join-Path $StageDir $LockfileName) -Force
}

$resolvedWorktree = [System.IO.Path]::GetFullPath($WorktreePath).TrimEnd('\', '/')
if (-not (Test-Path -LiteralPath $resolvedWorktree -PathType Container)) {
    Write-Error "Worktree directory not found: $resolvedWorktree"
    exit 1
}

$lockfilePath = Join-Path $resolvedWorktree $LockfileName
if (-not (Test-Path -LiteralPath $lockfilePath -PathType Leaf)) {
    Write-Error "$LockfileName not found in worktree: $resolvedWorktree"
    exit 1
}

# npm lockfile precedence: when both files exist, npm ci selects
# npm-shrinkwrap.json. A package-lock.json hash would then not be the lock
# npm actually applies, so this run refuses before reporting any success.
$shrinkwrapPath = Join-Path $resolvedWorktree 'npm-shrinkwrap.json'
if ($LockfileName -eq 'package-lock.json' -and (Test-Path -LiteralPath $shrinkwrapPath -PathType Leaf)) {
    $refusal = @{
        selectedLockfile = 'npm-shrinkwrap.json'
        reason = 'npm-selects-shrinkwrap'
        offline = $true
        worktreeTouched = $false
    }
    if ($VerifyOnly) {
        $refusal += @{ schema = 'worktree-deps-verify/1'; verdict = 'refused' }
    } elseif ($OfflineOnly) {
        $refusal += @{ schema = 'worktree-deps-attach/1'; verdict = 'refused'; source = 'worktree' }
    } else {
        $refusal += @{ schema = 'worktree-deps-refusal/1'; verdict = 'refused' }
    }
    Write-Receipt -Data $refusal
    Write-Error "Refusing to prove package-lock.json in '$resolvedWorktree': npm-shrinkwrap.json also exists and npm ci would select it. Set -LockfileName npm-shrinkwrap.json to prove the lock npm actually applies, or remove the shrinkwrap."
    exit 1
}

$sha256 = Get-LockfileSha256 -Path $lockfilePath
$nmPath = Join-Path $resolvedWorktree 'node_modules'
$resolvedCacheRoot = [System.IO.Path]::GetFullPath($CacheRoot).TrimEnd('\', '/')
$byLockDir = Join-Path $resolvedCacheRoot "by-lock\$sha256"
$byLockNm = Join-Path $byLockDir 'node_modules'

if ($VerifyOnly) {
    if (-not $NpmCacheDir -or -not [System.IO.Path]::IsPathRooted($NpmCacheDir)) {
        Write-Error '-VerifyOnly requires an absolute -NpmCacheDir'
        exit 1
    }
    if (-not (Test-Path -LiteralPath $NpmCacheDir -PathType Container)) {
        Write-Error "Offline npm cache not found: $NpmCacheDir"
        exit 1
    }
    $verifyDir = Join-Path ([System.IO.Path]::GetTempPath()) ("t-git-deps-verify-{0}-{1}" -f $PID, [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $verifyDir -Force | Out-Null
    try {
        Copy-LockInputs -StageDir $verifyDir
        $verifyCode = Invoke-OfflineNpmCi -StageDir $verifyDir
        if ($null -eq $verifyCode) { $verifyCode = 1 }
        $verifyVerdict = if ($verifyCode -eq 0) { 'verified' } else { 'failed' }
        Write-Receipt @{
            schema = 'worktree-deps-verify/1'
            verdict = $verifyVerdict
            offline = $true
            lockfileSha256 = $sha256
            exitCode = $verifyCode
            worktreeTouched = $false
        }
        if ($verifyCode -eq 0) { exit 0 } else { exit 1 }
    } finally {
        Remove-Item -LiteralPath $verifyDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$existingNm = Get-Item -LiteralPath $nmPath -Force -ErrorAction SilentlyContinue
if ($null -ne $existingNm) {
    $isReparse = [bool]($existingNm.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
    $provenExisting = $false
    $proofKind = $null
    if ($isReparse) {
        $targetText = ($existingNm.Target -join ', ')
        if ($targetText) {
            $targetFull = [System.IO.Path]::GetFullPath($targetText).TrimEnd('\', '/')
            $byLockFull = [System.IO.Path]::GetFullPath($byLockNm).TrimEnd('\', '/')
            if ($targetFull -ieq $byLockFull) {
                $provenExisting = $true
                $proofKind = 'junction->by-lock'
            } else {
                $targetManifest = Join-Path (Split-Path -Parent $targetFull) 'manifest.json'
                if (Test-Path -LiteralPath $targetManifest -PathType Leaf) {
                    try {
                        $m = Get-Content -LiteralPath $targetManifest -Raw -Encoding UTF8 | ConvertFrom-Json
                        if (([string]$m.lockfileSha256).ToUpperInvariant() -eq $sha256) {
                            $provenExisting = $true
                            $proofKind = 'target-manifest-lock-match'
                        }
                    } catch { }
                }
            }
        }
    }
    if ($OfflineOnly) {
        if (-not $provenExisting) {
            Write-Receipt @{ schema = 'worktree-deps-attach/1'; verdict = 'mismatch'
                source = 'existing'; lockfileSha256 = $sha256; offline = $true
                reason = 'existing node_modules does not prove the exact lock'
                preserved = $true }
            Write-Error "Refusing to certify existing node_modules at '$nmPath': it does not prove lock SHA256 $sha256. Existing contents were left intact."
            exit 1
        }
        Write-Receipt @{ schema = 'worktree-deps-attach/1'; verdict = 'attached'
            source = 'existing'; proof = $proofKind; lockfileSha256 = $sha256; offline = $true }
        Write-Output "OK: node_modules already proves the exact lock at '$nmPath' ($proofKind)"
        exit 0
    }
    if ($isReparse) {
        $target = ($existingNm.Target -join ', ')
        Write-Output "OK: node_modules already exists at '$nmPath' as junction -> $target"
    } else {
        Write-Output "OK: node_modules already exists at '$nmPath' as real directory"
    }
    exit 0
}

if (Test-Path -LiteralPath $byLockNm -PathType Container) {
    New-DirectoryJunction -LinkPath $nmPath -TargetPath $byLockNm
    Write-Output "OK: attached node_modules junction -> $byLockNm (exact by-lock SHA256 $sha256)"
    if ($OfflineOnly) {
        Write-Receipt @{ schema = 'worktree-deps-attach/1'; verdict = 'attached'
            source = 'by-lock'; lockfileSha256 = $sha256; offline = $true }
    }
    exit 0
}

if ($OfflineOnly) {
    # Exact-lock offline attach from an owned npm cache. No fallback profile
    # and no online install: a weaker verification is never accepted here.
    if (-not $NpmCacheDir -or -not [System.IO.Path]::IsPathRooted($NpmCacheDir)) {
        Write-Error '-OfflineOnly requires an absolute -NpmCacheDir'
        exit 1
    }
    if (-not (Test-Path -LiteralPath $NpmCacheDir -PathType Container)) {
        Write-Error "Offline npm cache not found: $NpmCacheDir"
        exit 1
    }
    $byLockParent = Join-Path $resolvedCacheRoot 'by-lock'
    New-Item -ItemType Directory -Path $byLockParent -Force | Out-Null
    $stageDir = Join-Path $byLockParent ".staging-$sha256-$PID"
    if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
    New-Item -ItemType Directory -Path $stageDir -Force | Out-Null
    try {
        Copy-LockInputs -StageDir $stageDir
        $offlineCode = Invoke-OfflineNpmCi -StageDir $stageDir
        if ($null -eq $offlineCode -or $offlineCode -ne 0) {
            throw "offline npm ci failed with exit code $offlineCode"
        }
        $manifest = [ordered]@{
            schemaVersion = 1
            createdAt = (Get-Date).ToUniversalTime().ToString('o')
            lockfileSha256 = $sha256
            snapshotKind = 'offline-owned-cache'
            offline = $true
        } | ConvertTo-Json -Depth 4
        Write-Utf8NoBom -Path (Join-Path $stageDir 'manifest.json') -Content ($manifest + "`n")
        if (-not (Test-Path -LiteralPath $byLockDir)) {
            Move-Item -LiteralPath $stageDir -Destination $byLockDir -Force
        } else {
            Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    } catch {
        Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Error $_.Exception.Message
        exit 1
    }
    New-DirectoryJunction -LinkPath $nmPath -TargetPath $byLockNm
    Write-Output "OK: installed exact offline cache and attached junction -> $byLockNm (SHA256 $sha256)"
    Write-Receipt @{ schema = 'worktree-deps-attach/1'; verdict = 'attached'
        source = 'offline-owned-cache'; lockfileSha256 = $sha256; offline = $true }
    exit 0
}

if (-not $NoOnlineInstall) {
    $npmrcPath = Join-Path $resolvedWorktree '.npmrc'
    $npmrc = Get-NpmrcConfig -NpmrcPath $npmrcPath
    if ($npmrc.Registry) {
        $reachable = Test-RegistryReachable -Url $npmrc.Registry -TimeoutSec $RegistryTimeoutSec -StrictSsl $npmrc.StrictSsl
        if ($reachable) {
            $byLockParent = Join-Path $resolvedCacheRoot 'by-lock'
            New-Item -ItemType Directory -Path $byLockParent -Force | Out-Null
            $stagingDir = Join-Path $byLockParent ".staging-$sha256-$PID"
            if (Test-Path -LiteralPath $stagingDir) {
                Remove-Item -LiteralPath $stagingDir -Recurse -Force
            }
            New-Item -ItemType Directory -Path $stagingDir -Force | Out-Null
            try {
                $pkgJsonPath = Join-Path $resolvedWorktree 'package.json'
                if (-not (Test-Path -LiteralPath $pkgJsonPath -PathType Leaf)) {
                    throw "package.json is required for online npm ci in $resolvedWorktree"
                }
                Copy-Item -LiteralPath $pkgJsonPath -Destination (Join-Path $stagingDir 'package.json') -Force
                Copy-Item -LiteralPath $lockfilePath -Destination (Join-Path $stagingDir $LockfileName) -Force
                if (Test-Path -LiteralPath $npmrcPath -PathType Leaf) {
                    Copy-Item -LiteralPath $npmrcPath -Destination (Join-Path $stagingDir '.npmrc') -Force
                }

                Push-Location $stagingDir
                try {
                    & npm ci --no-audit --no-fund
                    if ($LASTEXITCODE -ne 0) {
                        throw "npm ci failed with exit code $LASTEXITCODE"
                    }
                } finally {
                    Pop-Location
                }

                $lockManifest = [ordered]@{
                    schemaVersion  = 1
                    createdAt      = (Get-Date).ToUniversalTime().ToString('o')
                    lockfileSha256 = $sha256
                    snapshotKind   = 'exact-npm-ci'
                    registryUrl    = $npmrc.Registry
                } | ConvertTo-Json -Depth 4
                Write-Utf8NoBom -Path (Join-Path $stagingDir 'manifest.json') -Content ($lockManifest + "`n")

                if (-not (Test-Path -LiteralPath $byLockDir)) {
                    Move-Item -LiteralPath $stagingDir -Destination $byLockDir -Force
                } else {
                    Remove-Item -LiteralPath $stagingDir -Recurse -Force -ErrorAction SilentlyContinue
                }
            } catch {
                Remove-Item -LiteralPath $stagingDir -Recurse -Force -ErrorAction SilentlyContinue
                throw
            }

            New-DirectoryJunction -LinkPath $nmPath -TargetPath $byLockNm
            Write-Output "OK: installed exact by-lock cache and attached junction -> $byLockNm (SHA256 $sha256)"
            exit 0
        }
    }
}

$manifestPath = Join-Path $resolvedCacheRoot 'manifest.json'
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    Write-Error "Offline/fallback cache manifest not found: $manifestPath"
    exit 1
}

$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($null -eq $manifest.profiles) {
    Write-Error "No profiles defined in cache manifest: $manifestPath"
    exit 1
}

$exactProfile = $null
$fallbackProfile = $null

foreach ($prop in $manifest.profiles.PSObject.Properties) {
    $prof = $prop.Value
    $profPath = [string]$prof.nodeModulesPath
    if (-not $profPath -or -not (Test-Path -LiteralPath $profPath -PathType Container)) {
        continue
    }
    $profSha = ([string]$prof.lockfileSha256).ToUpperInvariant()
    if ($profSha -eq $sha256 -and $null -eq $exactProfile) {
        $exactProfile = [pscustomobject]@{ Name = $prop.Name; Value = $prof }
    }
    if ($prop.Name -eq 'feat-offline') {
        $fallbackProfile = [pscustomobject]@{ Name = $prop.Name; Value = $prof }
    } elseif ($null -eq $fallbackProfile) {
        $fallbackProfile = [pscustomobject]@{ Name = $prop.Name; Value = $prof }
    }
}

if ($null -ne $exactProfile) {
    $target = [string]$exactProfile.Value.nodeModulesPath
    New-DirectoryJunction -LinkPath $nmPath -TargetPath $target
    Write-Output "OK: attached node_modules junction -> $target (profile '$($exactProfile.Name)', snapshotKind=$($exactProfile.Value.snapshotKind), lockfile SHA256 $sha256)"
    if ($exactProfile.Value.notes) {
        Write-Output "NOTE: $($exactProfile.Value.notes)"
    }
    Write-Output "IMPORTANT: Do NOT run 'npm install' on top of this shared junction."
    exit 0
}

if ($null -ne $fallbackProfile) {
    $target = [string]$fallbackProfile.Value.nodeModulesPath
    New-DirectoryJunction -LinkPath $nmPath -TargetPath $target
    Write-Output "WARNING: lockfile SHA256 mismatch (worktree=$sha256, profile '$($fallbackProfile.Name)'=$($fallbackProfile.Value.lockfileSha256)). Attached fallback junction -> $target"
    if ($fallbackProfile.Value.notes) {
        Write-Output "NOTE: $($fallbackProfile.Value.notes)"
    }
    Write-Output "WARNING: Do NOT run 'npm install' on top of this shared junction."
    exit 0
}

Write-Error "No usable cached node_modules profile found under $resolvedCacheRoot"
exit 1