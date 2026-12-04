param([Parameter(ValueFromRemainingArguments = $true)][string[]]$CliArgs)
$skillRoot = Split-Path $PSScriptRoot -Parent
$item = Get-Item -LiteralPath $skillRoot -Force
$target = [string]@($item.Target)[0]
$realSkill = if ($target) { [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($item.Parent.FullName, $target)) } else { $skillRoot }
$cli = Join-Path $realSkill 'scripts\t-jira.mjs'
if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) {
    $checkout = Split-Path (Split-Path $realSkill -Parent) -Parent
    $cli = Join-Path $checkout 'scripts\t-jira.mjs'
    if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) { throw "Missing scripts/t-jira.mjs under $checkout" }
}
$node = if ($env:T_JIRA_NODE) { $env:T_JIRA_NODE } else { (Get-Command node -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
if (-not $node) {
    $mise = Join-Path $env:LOCALAPPDATA 'mise\installs\node\latest\node.exe'
    if (Test-Path -LiteralPath $mise -PathType Leaf) { $node = $mise } else { throw 'Node not found; set T_JIRA_NODE to node.exe' }
}
$effectiveArgs = @($CliArgs)
if (-not ($effectiveArgs -contains '--mode')) {
    $mode = $env:T_JIRA_MODE
    if (-not $mode) {
        # This launcher is the Dell entry. Lenovo-local Jira credentials select direct execution.
        $mode = if ($env:JIRA_SESSION_COOKIE -or $env:JIRA_PROTOCOL_TEST_MODE -eq '1') { 'lenovo-local' } else { 'bridge' }
    }
    $effectiveArgs += @('--mode', $mode)
}
if ($MyInvocation.InvocationName -ne '.' -or $CliArgs.Count -gt 0) {
    $oldCA = $env:NODE_USE_SYSTEM_CA
    try { $env:NODE_USE_SYSTEM_CA = '1'; & $node $cli @effectiveArgs; $code = $LASTEXITCODE }
    finally { $env:NODE_USE_SYSTEM_CA = $oldCA }
    exit $code
}
