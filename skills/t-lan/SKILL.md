---
name: t-lan
description: Run generic signed short jobs and caller-owned pipelines from Dell; diagnose queues, recover original job or operation IDs, and verify workers through t-lan.
---

# t-lan

Use the installed task-runner checkout on Dell. Locate it from the installed
`~/.agents/skills/t-lan` junction target, then resolve `scripts/t-lan.py` from
that checkout root. Use a Python interpreter from that installation environment:

```powershell
$skill = Get-Item -LiteralPath (Join-Path $HOME '.agents/skills/t-lan')
$checkout = Split-Path (Split-Path $skill.Target -Parent) -Parent
$py = & uv python find
& $py -X utf8 (Join-Path $checkout 'scripts/t-lan.py') --help --json
& $py -X utf8 (Join-Path $checkout 'scripts/t-lan.py') workflows
```

Use command-level `--help --json` for arguments and `docs/t-lan.md` in that
checkout for configuration, workflows, exit codes, and recovery. Preserve the
original operation or job ID when the outcome is unknown; inspect or recover it
before any further write. Worker host authority and queue verification are
separate; follow the CLI's returned next actions.

Jira runs through `t-jira` on Lenovo; Git and GitLab use their dedicated
`t-git` and `t-gitlab` routes. Branch transfer/publish and release retain their
dedicated workflows. Raw signed transport remains in `docs/lan-bridge.md`.

## Install on Dell

After the revision containing this skill is committed and available locally in
the installed task-runner checkout, use the pinned installer documented in
`skills/release/SKILL.md` and `skills/release/UPDATE.md`. It installs all
committed skills as managed junctions and emits a readback receipt; it refuses
foreign conflicts. This is a separate Dell step: the two-host rollout in
`t-jira` mode skips Dell skill installation and installs the sole Jira skill on
Lenovo. Do not run the all-skills installer on Lenovo for this purpose.

## Temporary Routing Exceptions

`scripts/routing_guard.py` is protected by default (`default_state: protected`) with no agent isolation. Only after a direct user request (`--user-authorized`), disable an exact `gitlab` or `jira` command temporarily (`--minutes` default `10`, `1..1440`) until explicit `enable` or expiry:

- `routing disable --service gitlab|jira --command "<TEXT>" --user-authorized [--minutes 10]`
- `routing enable --service gitlab|jira --command "<TEXT>"`
- `routing status --service gitlab|jira --command "<TEXT>"`
- `--help --json` (`routing-guard-cli/1`), `T_ROUTING_STATE_DIR` for fixtures, secret-free audit.
