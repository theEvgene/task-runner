---
name: t-jira
description: Read and change corporate Jira issues locally on Lenovo or from Dell through the signed LAN bridge, including planning, confirmation and recovery.
---

# t-jira

Discover and run the installed skill from any PowerShell cwd. Set `T_JIRA_NODE` to an absolute Node executable if it is not on PATH. The launcher enables Node's managed system CA for each invocation.

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-jira') -Force -ErrorAction Stop
$jira = Join-Path $link.FullName 'scripts\resolve.ps1'
$catalog = & $jira --help --json | ConvertFrom-Json
$catalog.commands.search
$catalog.commands.'read-fields'
```

For bulk discovery, run root help once and reuse `$catalog.commands` for all Jira specs.
Use `& $jira search --help --json` for command-specific `usage` and `& $jira workflows` for sequences.
The root `routing` entry is a summary. Run `& $jira routing --help --json` for the routing guard's subcommands and flags.

Compact issue reads use `read-fields --issue <KEY> --fields summary,assignee`.
The command already returns compact fields. Omit `--compact`.

Search accepts a JSON array of strings in a single `--terms` argument.
For example, the logical argv for a bounded search is
`t-jira search --instance jira3 --project LEL --terms '["login"]' --page-size 10 --max-pages 3`.
Use the installed launcher and preserve the JSON quotes.

## Hosts and modes

- The installed launcher is the Dell entry: by default it adds `--mode bridge` and runs the same CLI on Lenovo through `%USERPROFILE%\.config\task-runner\lan-bridge.json`. Inherited cookies never select a route.
- On Lenovo the signed worker already passes `--mode lenovo-local`. For direct installed-launcher use, explicitly select that mode (or `T_JIRA_MODE=lenovo-local` / `T_JIRA_LOCAL=1`). Direct `node scripts/t-jira.mjs` defaults to `lenovo-local`. `read-fields` and `search` use the authenticated Spirit Jira profile on Lenovo by default. On `JIRA_SPIRIT_*`, diagnose the Lenovo worker profile/installation and retry the read; never fall back automatically. Unmigrated operations need an explicitly provisioned legacy Lenovo session (see the protocol docs); no local credential file is used. On `JIRA_SESSION_*`, restore that session and recover the original operation if one exists.
- Help, `workflows`, and `validate` are offline in every mode. Bridge mode needs owner-provided `lenovo_jira_working_dir` and `jira_instance`; a missing field is a `bridge_config_missing` blocker, never an invented value.

## Working safely

When reporting a corporate Jira issue or subtask, give the user a direct
clickable Jira URL. T3 Code's `link_issue` does not support `jira3.tcsbank.ru`.
Skip chat attachment for both URLs and bare issue keys, and omit attachment
status from the reply. Keep requested parent and issue links within Jira.

Read operations run directly. For writes, create a plan with `--op-id`, inspect it, and confirm once using the returned digest. Keep the original `--op-id` for every follow-up call; it travels unchanged through Dell, Lenovo, and recovery. If a write is interrupted or its outcome is unknown, use `status --op-id <id>` and `resume --op-id <id>` with the original operation rather than submitting a new write. A bridge wait expiry carries the original `job_id`; `--job-id <32hex>` re-reads only a job this Dell state published for the same request, and a changed bridge route refuses a repeated write instead of publishing it again. `resume` reuses the original signed job or asks Lenovo to reconcile. A planning 401 reports `phase: planning`, `mutation: not_attempted`, and writes nothing.

Idempotent state convergence uses `ensure`: `ensure --op-id <id> --issue <LEL-KEY> [--assignee <LOGIN|me>] [--status <ID|NAME>]` (at least one target). Already-satisfied targets are skipped; if every target already holds, the plan is `Completed` with `writes: 0` and needs no confirmation. `--assignee me` resolves the authenticated Jira login during read-only planning, and the confirmation digest binds the resolved login and status route. `confirm` executes only the needed assignment/status steps and verifies final status and assignee readback. On `Unknown`, keep the same `--op-id`, run `status`, then `resume`: resume reconciles readback and continues only unattempted steps without replaying an attempted assignment or transition.

Creation authoring rules for `create-subtask` (single and batch) and `create-backlog-issue`: never include checklist fields (for example `checklist`, `Checklist`, `Чек-лист`, or a checklist custom field) or engineering-hour/time-estimate fields (for example `timeoriginalestimate`, `timeestimate`, engineering hours/effort, `Инженерные часы`, `Оценка трудозатрат`) in `--fields` or batch `fields`. Offline parsing and live create metadata reject them before any creation POST because custom field ids vary per instance. Put checklist content in `description` when the user needs it recorded. If a creation payload supplies `assignee`, completion requires the actual readback assignee to equal that exact login; a mismatch stays Unknown and is never retried blindly.

Description and checklist edits are targeted and evidence-gated: `edit-meta` reads editmeta and the current hash; `edit --expected-hash <hash>` plans only `--description`/`--description-file` replacement and `--clear-checklist customfield_<digits>` clearing, and only when editmeta reports each field `set`-writable. The plan is stale if the hash, status, or parent changed; confirm rechecks them and verifies exact description and empty checklist readback. Never assign through `edit`.

Bridge receipts keep the Lenovo result and add `mode`, `job_id`, the original `op_id`, and canonical `links.issue`/`links.parent` URLs. File inputs are staged to the shared LAN folder; if the shared folders are not configured the call refuses with `input_staging_required`. Never put a cookie, token, or secret in arguments, staged files, or logs.

Managed HTTP (opt-in): use `auth-login` locally on Lenovo for first proof (interactive without the optional approved OTP binding). With that binding, ordinary commands renew on demand; `auth-check` only checks and `auth-close` pauses renewal. A pause recorded before this revision, with no active session, is recoverable once: `auth-login --mode bridge --confirm-legacy-pause` from Dell (same flag locally) forwards only the flag over the existing signed transport and runs the unchanged Lenovo login; the single use is recorded before the provider, so a replay after a failure or a later close is refused, and unconfirmed bridge login and bridge `auth-close` stay refused. See `docs/t-jira-auth.md` and `docs/t-jira-auth-otp.md`; never forward the login inputs through the queue. The shipped direct-HTTP provider performs the observed single-field legacy cookie handoff, a bounded login re-entry that only re-prompts for Totp, and the post-reentry second handoff only as a strict repeat of the authorize context already validated; it never repeats the password. For uncertain writes, status/resume the original operation after restoring access.

When asking the operator to run `auth-login` locally on Lenovo (for example after `JIRA_AUTH_REQUIRED`), do **not** give bare `t-jira auth-login --mode lenovo-local` (it is not on `PATH` and requires `T_JIRA_HTTP_AUTH` + `T_JIRA_AUTH_CONFIG` from `$env:LOCALAPPDATA\task-runner\jira-auth`, not `Documents`). Always give this exact ready-to-run PowerShell command:

```powershell
$matches = @(Get-ChildItem "$env:LOCALAPPDATA\task-runner\jira-auth\*.json" -ErrorAction SilentlyContinue | Where-Object {
  try {
    $raw = Get-Content -LiteralPath $_.FullName -Raw
    if (-not $raw -or -not $raw.TrimStart().StartsWith('{')) { return $false }
    $doc = $raw | ConvertFrom-Json
    $prop = if ($doc -is [pscustomobject]) { $doc.PSObject.Properties | Where-Object { $_.Name -ceq 'schema' } | Select-Object -First 1 }
    ($null -ne $prop) -and ($prop.Value -is [string]) -and ($prop.Value -ceq 't-jira-auth-config/1')
  } catch { $false }
})
if ($matches.Count -ne 1) {
  Write-Error "Expected exactly 1 t-jira-auth-config/1 profile in $env:LOCALAPPDATA\task-runner\jira-auth, found $($matches.Count). Run the explicit-path command below with your chosen profile."
} else {
  $env:T_JIRA_HTTP_AUTH = "managed"
  $env:T_JIRA_AUTH_CONFIG = $matches[0].FullName
  & "$env:USERPROFILE\.agents\skills\t-jira\scripts\resolve.ps1" auth-login --mode lenovo-local
}
```

If multiple profiles exist (or to target a specific profile explicitly without scanning), validate the chosen file and its schema first, then run `auth-login`:

```powershell
$profilePath = "$env:LOCALAPPDATA\task-runner\jira-auth\<profile>.json"
$valid = (Test-Path -LiteralPath $profilePath -PathType Leaf) -and $(try {
  $raw = Get-Content -LiteralPath $profilePath -Raw
  if (-not $raw -or -not $raw.TrimStart().StartsWith('{')) { $false } else {
    $doc = $raw | ConvertFrom-Json
    $prop = if ($doc -is [pscustomobject]) { $doc.PSObject.Properties | Where-Object { $_.Name -ceq 'schema' } | Select-Object -First 1 }
    ($null -ne $prop) -and ($prop.Value -is [string]) -and ($prop.Value -ceq 't-jira-auth-config/1')
  }
} catch { $false })
if (-not $valid) {
  Write-Error "Profile '$profilePath' is missing or does not have schema 't-jira-auth-config/1'. Aborting without launching auth-login."
} else {
  $env:T_JIRA_HTTP_AUTH = "managed"
  $env:T_JIRA_AUTH_CONFIG = (Resolve-Path -LiteralPath $profilePath).Path
  & "$env:USERPROFILE\.agents\skills\t-jira\scripts\resolve.ps1" auth-login --mode lenovo-local
}
```

## Local broker, readiness and safe recovery after a worker epoch

Only the legacy memory broker needs this recovery. With the installed owner-only
readable session file (`Documents\performance\task-runner\jira-auth\session.txt`,
JSON authenticated by the profile key), an unexpired session survives a normal
worker restart. Readiness and `auth-check` do not require a live broker process:
with no broker listening, `auth-check` still reports `state: "READY"` with
`brokerState: "BROKER_NOT_RUNNING"` once the session is verified. Never start a
standby broker from Dell, from the signed queue, from a worker job, or through
Task Scheduler, registry or COM; do not create a second broker, change the
profile, or pass login data through the queue.

Machine-readable states on `auth-check` and managed-auth failures:

- `READY` — the session is verified; repeat the interrupted read. A
  `BROKER_NOT_RUNNING` broker state does not change this verdict.
- `BROKER_NOT_RUNNING` — no loopback broker is listening; readiness still uses
  the readable session file. Legacy broker recovery is optional and local only.
- `AUTH_INTERACTION_REQUIRED` — run the single Lenovo `auth-login` step above.
- `AUTH_EXPIRED` — the readable session expired or failed Jira proof; run the
  single Lenovo `auth-login` step above.
- `AUTH_BUSY` — another agent holds the local login lock and owns the one
  interactive prompt. Wait and repeat `auth-check`; do not start a parallel
  login, a second prompt, or another broker. The 2FA code is entered only in
  the interactive Lenovo terminal.
- `WORKER_EPOCH_CHANGED` — verify the worker binding/epoch and repeat
  `auth-check`; a changed epoch during an in-flight login is not accepted.
- `NETWORK_UNAVAILABLE` — check Lenovo/Jira connectivity and retry
  `auth-check`; do not loop interactive prompts or re-submit uncertain writes.

If the legacy memory broker must be recovered after a worker epoch change, use
only a pre-authorized local mechanism on Lenovo, started by the operator in an
interactive Lenovo terminal with the existing `T_JIRA_AUTH_CONFIG` profile. The
only local entrypoint is the existing script with `--broker-standby` (for
example `node <lenovo-checkout>\scripts\t-jira-auth-local.mjs --broker-standby`).
Verify it is running and repeat `auth-check`. If no pre-authorized local
mechanism or checkout is available, show this local step to the operator and
stop; do not substitute a scheduler, remote launch, queue job or profile edit.
Managed requests run serially per client. The default batch worker budget is
600 s. On timeout, use `status` then `resume` with the original `--op-id`. Never
resubmit an uncertain write. See
`docs/t-jira.md#standby-broker-recovery-after-a-worker-epoch`.

## Temporary Routing Exceptions

Protected by default. See [docs/routing.md](../../docs/routing.md) for `routing disable|enable|status` (`--user-authorized`, `enable` + `status` after operation).
