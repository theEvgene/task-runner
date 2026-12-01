param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

$skillRoot = Split-Path $PSScriptRoot -Parent
$skillItem = Get-Item -LiteralPath $skillRoot -Force -ErrorAction SilentlyContinue
$realSkill = if ($skillItem -and @($skillItem.Target)[0]) { [string]@($skillItem.Target)[0] } else { $skillRoot }
$checkout = Split-Path (Split-Path $realSkill -Parent) -Parent
$cli = Join-Path $checkout 'scripts\t-gitlab.py'
if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {
    throw "Missing scripts/t-gitlab.py under $checkout"
}

$cfgPath = Join-Path $env:USERPROFILE '.config\task-runner\lan-bridge.json'
$py = $null
if (Test-Path -LiteralPath $cfgPath -PathType Leaf) {
    $cfgObj = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfgObj.dell_python -and (Test-Path -LiteralPath $cfgObj.dell_python -PathType Leaf)) {
        $py = [string]$cfgObj.dell_python
    }
}
if (-not $py -and $env:PYTHON -and (Test-Path -LiteralPath $env:PYTHON -PathType Leaf)) {
    $py = $env:PYTHON
}
if (-not $py) {
    $py = Get-ChildItem (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python*\python.exe') -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $py) {
    $py = Get-Command python3, python -CommandType Application -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike '*\WindowsApps\*' } |
        Select-Object -First 1 -ExpandProperty Source
}
if (-not $py) {
    $uvCmd = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($uvCmd) {
        $uvOut = & $uvCmd.Source python find --no-project --offline --no-python-downloads 2>$null
        if ($LASTEXITCODE -eq 0 -and $uvOut) {
            $candidate = ([string](@($uvOut)[0])).Trim()
            if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { $py = $candidate }
        }
    }
}
if (-not $py -or -not (Test-Path -LiteralPath $py -PathType Leaf)) {
    throw 'Dell Python interpreter not found; set dell_python in ~/.config/task-runner/lan-bridge.json.'
}

if ($CliArgs -and $CliArgs.Count -gt 0) {
    & $py -X utf8 $cli @CliArgs
    exit $LASTEXITCODE
}
