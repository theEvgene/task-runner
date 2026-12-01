---
name: t-gitlab
description: Corporate GitLab MR and CI operations from Dell over the signed LAN bridge (`scripts/t-gitlab.py`). Use for MR overview, diff, discussions, replies, resolves, inline comments, create-mr, set-draft/ready, close-mr, append-image, approve, rebase, CI job logs, and failed job retries, including Russian requests («открой/создай MR», «сделай MR Ready», «убери Draft», «переведи в Draft», «посмотри diff/комментарии/треды», «ответь/зарезолвь тред», «оставь inline-комментарий», «апрувни MR», «сделай rebase MR», «прикрепи картинку в MR», «проверь CI/пайплайн», «посмотри лог джобы», «перезапусти/ретрай упавшую джобу», «закрой MR», «дочитай/продолжи по op-id»).
---

# t-gitlab

Thin pointer. `docs/t-gitlab.md` and `scripts/t-gitlab.py` inside the installed
`task-runner` checkout own all command schemas, exit codes, and safety gates;
`docs/lan-bridge-config.md` owns LAN settings. Corporate GitLab auth
(`dp glab api`) stays on Lenovo only — never pass tokens on Dell or print
bridge secrets/configs.

## Discover CLI and Python from any cwd (PowerShell)

Resolve the installed `task-runner` checkout from the `t-gitlab` skill link
and pick the Dell Python interpreter without relying on current directory or
`python` on `PATH`:

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-gitlab') -Force -ErrorAction Stop
$target = @($link.Target)[0]
$checkout = if ($target) {
  Split-Path (Split-Path $target -Parent) -Parent
} else {
  Split-Path (Split-Path $link.FullName -Parent) -Parent
}
$cli = Join-Path $checkout 'scripts\t-gitlab.py'
if (-not (Test-Path -LiteralPath $cli)) { throw "Missing scripts/t-gitlab.py under $checkout" }

$cfgPath = Join-Path $env:USERPROFILE '.config\task-runner\lan-bridge.json'
$py = $null
if (Test-Path -LiteralPath $cfgPath) {
  $cfgObj = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($cfgObj.dell_python -and (Test-Path -LiteralPath $cfgObj.dell_python)) {
    $py = [string]$cfgObj.dell_python
  }
}
if (-not $py -and $env:PYTHON -and (Test-Path -LiteralPath $env:PYTHON)) { $py = $env:PYTHON }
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
    $py = & $uvCmd.Source python find --no-project --offline --no-python-downloads
  }
  if (-not $py -or -not (Test-Path -LiteralPath $py -PathType Leaf)) {
    throw 'Dell Python interpreter not found; set dell_python in ~/.config/task-runner/lan-bridge.json.'
  }
}
```

Invoke with `& $py -X utf8 $cli ...` (never `Set-Location` required; pass absolute `--image-file`, `--body-file`, `--position-file` paths from caller cwd).

## Russian intent triggers

- «покажи/проверь MR, статус, апрувы, CI, упавшие джобы» -> `overview --url <MR_URL>`
- «сделай MR Ready / убери Draft / переведи в Draft» -> `set-draft --url <MR_URL> --ready|--draft`
- «открой/создай MR», «закрой MR», «добавь/прикрепи картинку в MR», «сделай ребейз/rebase MR» -> `create-mr`, `close-mr`, `append-image`, `rebase`
- «посмотри diff / комментарии / обсуждения / треды» -> `diff`, `discussions [--unresolved]`
- «ответь в тред», «резолвь/закрой/открой тред», «inline-комментарий», «апрувни MR» -> `reply`, `resolve`, `comment-line`, `approve`
- «лог упавшей джобы», «перезапусти/ретрай упавшую джобу» -> `job-log`, `job-retry`
- «проверь статус / продолжи / дочитай по op-id» -> `status --op-id <OP_ID>`, `resume --op-id <OP_ID>`

## Offline help, planning, and same-`--op-id` recovery

Run discovery and preflight offline before live calls (zero queue/network):

- `& $py -X utf8 $cli --help --json` (exact 20-command machine schema + exit codes)
- `& $py -X utf8 $cli workflows` (standard multi-step flows)
- `& $py -X utf8 $cli validate --target-command <cmd> ...` (offline input check)
- Append `--plan` (or `--dry-run`) to preview endpoints without writing GitLab.
- Use `read-chunk --handle <H> --chunk <N>` when `diff`/`discussions`/`job-log` returns chunks.

Rules for live runs and failures:

- Default `--mode auto` routes through the signed LAN bridge and **fails closed** on Dell (`bridge_config_missing`, exit `2`) when LAN configuration is missing. Report missing config per `docs/lan-bridge-config.md`; never attempt local GitLab calls on Dell (`--mode lenovo-local` is solely for Lenovo worker execution).
- Pass `--op-id <OP_ID>` on writes. On exit `3` or `5` (bridge timeout or uncertain mutation), **never resubmit a new write**: inspect `status --op-id <OP_ID>` and run `resume --op-id <OP_ID>` with the identical `--op-id` to re-fetch the existing queue job or perform read-only GitLab reconciliation.

## Route boundaries

- Single Ready/Draft toggle -> `t-gitlab set-draft --ready|--draft`; full history prep + current-head gate + Ready -> `docs/mr-ready.md`.
- Single CI overview / job log / job retry -> `t-gitlab overview|job-log|job-retry`; strict SHA + `pipeline-observer-checks/1` profile verdict -> `docs/pipeline-observer.md`.
- Dell-to-Lenovo branch transfer / publish -> `docs/dell-lan.md` or `docs/dell-lan-standalone.md`; explicit private GitHub mirroring -> `skills/mirror-mr/SKILL.md` (`docs/mirror-mr.md`).
