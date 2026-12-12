# Narrow Windows Shell Link boundary; no shell execution of shortcut content.
param([Parameter(Mandatory=$true)][ValidateSet('locate','read','save')][string]$Action)
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
try {
    $data = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($Action -eq 'locate') {
        @{desktop = [Environment]::GetFolderPath('DesktopDirectory')} | ConvertTo-Json -Compress
        exit 0
    }
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut([string]$data.path)
    if ($Action -eq 'save') {
        $link.TargetPath = [string]$data.target
        $link.Arguments = [string]$data.arguments
        $link.WorkingDirectory = [string]$data.workingDirectory
        $link.Save()
    }
    @{target = $link.TargetPath; arguments = $link.Arguments; workingDirectory = $link.WorkingDirectory} | ConvertTo-Json -Compress
} catch {
    [Console]::Error.WriteLine('shortcut COM operation refused')
    exit 2
}
