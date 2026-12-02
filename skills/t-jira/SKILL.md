---
name: t-jira
description: Read and change corporate Jira issues locally on Lenovo through the task-runner Jira CLI, including planning, confirmation and recovery.
---

# t-jira

Discover and run the installed skill from any PowerShell cwd. Set `T_JIRA_NODE` to an absolute Node executable if it is not on PATH. The launcher enables Node's managed system CA for each invocation.

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-jira') -Force -ErrorAction Stop
& (Join-Path $link.FullName 'scripts\resolve.ps1') --help --json
```

Invoke `resolve.ps1 <command> ...`. Use `--help --json`, command help, and `workflows` to discover current arguments and sequences. Read operations run directly. For writes, create a plan, inspect it, and confirm using the returned plan details. If a write is interrupted or its outcome is unknown, use `status` and `resume` with the original operation rather than submitting a new write.
