# Register one limited, interactive, expiring restart action via the OS service.
# No credentials, elevation, breakaway flags, repeating trigger or fallback.
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
# The scheduler returns either a SID or an account name; normalize both to a SID.
function Resolve-ReadbackSid($value) {
    $text = [string]$value
    if ([string]::IsNullOrWhiteSpace($text)) { throw 'task readback mismatch' }
    try { return [Security.Principal.SecurityIdentifier]::new($text).Value } catch { }
    try { return [Security.Principal.NTAccount]::new($text).Translate([Security.Principal.SecurityIdentifier]).Value }
    catch { throw 'task readback mismatch' }
}
try {
    $data = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($data.token -cnotmatch '^[0-9a-f]{32}$') { throw 'invalid token' }
    $name = 'task-runner-worker-restart-' + $data.token
    $script = Join-Path ([string]$data.checkout) 'scripts\lenovo_worker\rollout_handoff.py'
    $arguments = '"' + $script + '" run --token ' + $data.token
    $start = [DateTimeOffset]::FromUnixTimeSeconds([long]$data.notBefore)
    $end = [DateTimeOffset]::FromUnixTimeSeconds([long]$data.expiresAt)
    if ($end -le [DateTimeOffset]::UtcNow -or ($end - $start).TotalSeconds -ne 20) { throw 'invalid window' }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $folder = $service.GetFolder('\')
    $definition = $service.NewTask(0)
    $definition.RegistrationInfo.Description = 'One verified task-runner rollout restart; expires automatically.'
    $definition.Principal.UserId = $sid
    $definition.Principal.LogonType = 3 # interactive token, current user
    $definition.Principal.RunLevel = 0 # least privilege
    $settings = $definition.Settings
    $settings.Enabled = $true
    $settings.AllowDemandStart = $false
    $settings.StartWhenAvailable = $false
    $settings.MultipleInstances = 2 # ignore new
    $settings.DisallowStartIfOnBatteries = $false
    $settings.StopIfGoingOnBatteries = $false
    $settings.ExecutionTimeLimit = 'PT5M'
    $settings.DeleteExpiredTaskAfter = 'PT1M'
    $trigger = $definition.Triggers.Create(1) # one time, not recurring
    $trigger.StartBoundary = $start.ToString('yyyy-MM-ddTHH:mm:sszzz')
    $trigger.EndBoundary = $end.ToString('yyyy-MM-ddTHH:mm:sszzz')
    $action = $definition.Actions.Create(0)
    $action.Path = [string]$data.python
    $action.Arguments = $arguments
    $action.WorkingDirectory = [string]$data.checkout
    # CREATE only: never replace another task (even one with our name).
    if ([DateTimeOffset]::UtcNow -ge $start) { throw 'restart registration missed start boundary' }
    $null = $folder.RegisterTaskDefinition($name, $definition, 2, $sid, $null, 3)
    $observed = $folder.GetTask($name)
    $read = $observed.Definition
    $readSid = Resolve-ReadbackSid $read.Principal.UserId
    if (!$observed.Enabled -or $read.Triggers.Count -ne 1 -or $read.Actions.Count -ne 1 -or
        $readSid -ne $sid -or $read.Principal.LogonType -ne 3 -or $read.Principal.RunLevel -ne 0 -or
        $read.Actions.Item(1).Path -ne $action.Path -or $read.Actions.Item(1).Arguments -cne $arguments -or
        $read.Actions.Item(1).WorkingDirectory -ne $action.WorkingDirectory -or
        [DateTimeOffset]::Parse($read.Triggers.Item(1).StartBoundary) -ne $start -or
        [DateTimeOffset]::Parse($read.Triggers.Item(1).EndBoundary) -ne $end -or
        $read.Triggers.Item(1).Type -ne 1 -or $read.Settings.MultipleInstances -ne 2 -or
        $read.Settings.StartWhenAvailable -or $read.Settings.AllowDemandStart) { throw 'task readback mismatch' }
    if ([DateTimeOffset]::UtcNow -ge $start) { throw 'restart readback missed start boundary' }
    @{state='scheduled'; taskName=$name; notBefore=[long]$data.notBefore; expiresAt=[long]$data.expiresAt} | ConvertTo-Json -Compress
} catch {
    [Console]::Error.WriteLine('restart task registration/readback refused')
    exit 2
}
