# t-jira

`scripts/t-jira.mjs` is the Jira CLI. It runs directly on Lenovo (credentials,
operation state, input files and chunks local) and is the Dell entry to that
same CLI through the existing signed LAN queue. Dell never receives a Jira
session: it sends one rendered command and reads the authenticated receipt.

For bulk discovery, parse root help once and look up each Jira command by name.
Run this PowerShell example from the repository root.

```powershell
$catalog = node scripts/t-jira.mjs --help --json | ConvertFrom-Json
$catalog.commands.search.options
$catalog.commands.'create-subtask'.required_options
```

Each Jira spec matches the corresponding entry in command help. For a specific
`usage` line, run `node scripts/t-jira.mjs search --help --json`. Root help only
summarizes `routing`. Run `node scripts/t-jira.mjs routing --help --json` for
the delegated routing guard's subcommands and flags.

Use `workflows` to discover sequences and `validate` to check fields before
reading an issue. Help, `workflows`, and
`validate` are offline and never need auth or bridge settings.

## Modes

| Mode           | Where  | Behavior                                                                                                                            |
| -------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `lenovo-local` | Lenovo | Default for a direct `node scripts/t-jira.mjs` call. Runs the CLI on this host.                                                     |
| `bridge`       | Dell   | Publishes one signed job that runs `resolve.ps1 ... --mode lenovo-local` on Lenovo, then waits for the verified result.             |
| `auto`         | either | `lenovo-local` only with `T_JIRA_LOCAL=1` or explicit fixture mode; otherwise require `bridge` (missing configuration is an error). |

The installed launcher (`skills/t-jira/scripts/resolve.ps1`) is the Dell entry:
it selects `--mode bridge` by default, ignoring inherited Jira cookies.
Set `--mode lenovo-local` (or `T_JIRA_MODE=lenovo-local` / `T_JIRA_LOCAL=1`)
only on Lenovo for direct execution. A Lenovo worker invocation already
carries `--mode lenovo-local` from the signed request. Production `read-fields` and `search` use Spirit Jira on Lenovo by default.
The worker account must have an authenticated Spirit Jira profile and a trusted
local `dp.exe` (absolute `T_JIRA_DP_EXE` or the worker PATH). No Jira credential
file or Dell credential is read. `T_JIRA_READ_EXECUTOR=legacy` is an explicit
Lenovo-only compatibility selection; there is no automatic fallback.
Unmigrated operations, including writes, still use the legacy protocol and need
an explicitly provisioned worker session as described in [Jira protocol](jira-protocol.md#session-inputs).

## Signed bridge settings

Read `%USERPROFILE%\.config\task-runner\lan-bridge.json` (override path with
`T_JIRA_BRIDGE_CONFIG`; see [shared LAN bridge settings](lan-bridge-config.md)).
Bridge mode requires, with absolute paths:

- `queue_dir`, `key_file`, `key_format` (`raw` or `base64`) — the existing
  signed queue. The key is loaded by the transport helper and is never printed.
- `dell_python` — the absolute Dell interpreter that runs the transport helper.
- `lenovo_jira_working_dir` — the installed t-jira skill directory on Lenovo.
- `jira_instance` — named instance `jira3` or a full bare host such as
  `jira3.tcsbank.ru`, used only to build canonical `https://<host>/browse/<KEY>`
  links. A named instance resolves to its canonical host; an unknown short
  alias is refused rather than turned into a URL.

Optional: `shared_dell_dir` / `shared_lenovo_dir` (file staging and shared
result chunks), `wait_seconds` (600), `poll_seconds` (adaptive by default, starting at 0.25 s and doubling up to 2 s, fixed when explicitly set),
`status_probe_seconds` (15), `job_timeout_seconds` (1..600, default 300 or
600 for `create-subtask --file` and its recorded confirm/resume), and
`max_output_bytes` (262144). Owner-provided values are never invented: a missing
field is a `bridge_config_missing` blocker naming it.

Every bridge receipt keeps the Lenovo result contract and adds `mode: "bridge"`,
`job_id`, the original `op_id`, and `links` (`issue`/`parent` canonical URLs).
`bridge_request_conflict` refuses an `--op-id` reused with a different request.

The Dell state directory (`T_JIRA_BRIDGE_STATE_DIR`) also stores the route that
first carried each `--op-id` and a per-job binding of command, request digest,
op-id and route. After a settings change, repeating an unknown write refuses
with `bridge_route_changed` instead of publishing the same operation to the new
queue; `status`/`resume` keep recovering the original job on its original
route. `--job-id <32hex>` accepts only a job this state published for the same
command, digest and op-id (and the same issue for a read): another job, another
issue, or a read under `confirm` refuses with `bridge_job_mismatch` /
`bridge_job_unbound` before any result is exposed and before any new
submission.

### Exact wait, timeout, and response-loss recovery

A signed job keeps its original id through every transport failure; Dell never
publishes a replacement job for a timed-out or lost response.

- **Wait expiry** (`BRIDGE_WAIT_TIMEOUT`, exit `1`): the Dell helper wait (or a
  spawn timeout/signal) expired while the Lenovo job may still be running or
  finished. The result is `ok: false`, `state: "Unknown"`, top-level original
  `job_id` (and `op_id` when the operation has one), `error.mutation` `unknown`
  for an `--op-id` operation or `not_attempted` for a read, and machine-readable
  `next_actions`: `status --op-id <id>` + `resume --op-id <id>` for an
  operation, or `fetch` with `--mode bridge --job-id <original-job-id>` for a
  read/auth check. Do not repeat the write or start a new job id.
- **Worker timeout** (`BRIDGE_JOB_TIMEOUT`, exit `1`): a Lenovo payload with
  `exit_code: 124`, `timed_out: true`, or `termination: "timeout"` is never
  success, even when its partial stdout looks like a successful receipt. The
  bridge normalizes it to `ok: false`, `state: "Unknown"`, top-level original
  `job_id`, `error.mutation` `unknown`/`not_attempted`, and the same
  `status`/`resume` or `fetch` actions, and strips all partial receipt fields
  (no `Completed`, readback, issue fields, or success state).
- **Pending `status`/`resume` fetch timeout**: re-reading the pending original
  job keeps that original `job_id` in the timeout result. It never falls
  through to build or publish another signed job; a non-timeout pending fetch
  failure returns a typed `bridge_fetch_failed` error that still names the
  original `job_id`.
- **`--job-id` fetch timeout**: returns the same top-level original `job_id`,
  `state: "Unknown"`, `BRIDGE_WAIT_TIMEOUT`, and a `fetch` action for that same
  id; it performs no second submission.
- **Response loss after publish** (`BRIDGE_RESPONSE_LOST`, exit `1`): if the
  helper response is lost or unreadable after it may have published the job,
  the result stays `ok: false`, `state: "Unknown"` with the original `job_id`
  and same-id recovery actions; the operation record is marked `unknown`.
  Repeating the same plan/confirm with the same `--op-id` reuses the
  deterministic job id, observes `job_exists`, and fetches that original job
  instead of replaying the write. A helper that failed to start is reported
  separately as `bridge_helper_failed` with `stage: "start"`; unreadable output
  is `stage: "output"`.
- **Operator recovery order**: run `status --op-id <id>` (or the returned
  `fetch` action for a read/auth check), then `resume --op-id <id>` only when
  reconciliation is needed. Never issue a second `confirm`, a second login
  command, or a new `--op-id`/job id for an unknown write. The original job id
  stays authoritative even after route changes; restore the original route if
  recovery reports `bridge_route_changed`.

## Workflows

To validate selected fields before reading, run
`t-jira validate --issue LEL-1 --fields summary,status`. Use the same issue
and field list with `read-fields`.

1. **Read**: `read-fields --issue LEL-1 --fields summary,status` (also
   `extract`, `siblings`, `search`). Results that exceed the envelope are stored
   as chunks; with both shared folders configured, `read-chunk` reads the same
   chunk on Dell. Without them the receipt reports the chunk handle and the
   chunk stays Lenovo-local.

   To reduce local CLI calls, use `t-jira read-chunk --id <UUID> --offset 0 --pages 3`.
   Only `read-chunk` accepts `--pages` (1 through 3, default 1). The same
   `text` field holds one contiguous slice of up to 16,000 UTF-8 bytes per
   requested page, ending on a character boundary. Follow the returned
   `next_actions` argv with the same mode until `next_offset` is null.
   It preserves multi-page requests. Use the returned byte offset even
   when redaction changes the displayed length. Multi-page reads fail if
   encoded output exceeds 262,144 bytes or the configured bridge limit.
   Retry the same offset with fewer pages.
2. **Plan then confirm**: writes plan with `--op-id` and return
   `AwaitingConfirmation` plus a `confirmation` digest. Inspect the plan, then
   run `confirm --op-id <id> --digest <digest>` exactly once. The original
   `--op-id` travels unchanged through Dell, Lenovo, and recovery.
3. **Unknown or interrupted**: never resubmit. `status --op-id <id>` reads the
   current state; `resume --op-id <id>` reuses the original signed job when one
   is still pending, otherwise asks Lenovo to reconcile the original operation.
   A repeated plan/confirm with the same `--op-id` and identical request replays
   the cached receipt; only `--job-id <32hex>` re-reads a job this Dell state
   published for that same request.
4. **Planning auth failure**: a 401 during planning is a planning failure, not
   a write attempt. The receipt keeps `error.phase: "planning"` and
   `error.mutation: "not_attempted"`, exits `1`, and is cached as `no_mutation`.

## Assignment

Managed sessions use the Jira Server assignee REST endpoint with the login
name. Legacy sessions use the existing form token. Inspect the current
assignee, parent and status in the plan before confirming. A changed value
invalidates the plan. A server rejection after dispatch differs from a local
failure before dispatch. Recover uncertain outcomes with the original ID.

## Ensure assignee and status

`ensure` converges one issue's assignee and/or status in a single two-phase
operation:

```text
t-jira ensure --op-id <ID> --issue <LEL-KEY> [--assignee <LOGIN|me>] [--status <ID|NAME>]
```

At least one of `--assignee` or `--status` is required. `--assignee me` is
resolved read-only during planning through `GET /rest/api/2/myself`; the
resolved login is shown in the plan and bound into the confirmation digest.
Targets already satisfied on the live issue are skipped. When both targets
already hold, the command publishes a `Completed` no-op receipt with
`writes: 0` and no confirmation is needed. Otherwise the plan is
`AwaitingConfirmation` with the resolved assignee and status route; `confirm`
executes only the needed assignment and route steps and verifies the final
status id and assignee by readback.

A partial failure stays `Unknown` under the same `--op-id`. `status` shows the
recorded local progress and `resume` reconciles live readback: it completes
without writes when both targets already hold, or continues only unattempted
remaining steps. Recorded assignment or transition intents are never replayed
blindly; an attempted assignment/transition with unproven attribution or
readback stays `Unknown`.

## Creation payload guards

Single and batch creation (`create-subtask`, `create-backlog-issue`) prohibit
checklist and engineering-hour/time-estimate fields. The offline
normalization/parse layer rejects obvious field ids (`checklist`,
`timeoriginalestimate`, `engineering_hours`, and similar), and planning also
checks supplied field ids against live create metadata names, labels, keys, and
schemas, because instance-specific checklist/time custom field ids vary. The
rejection happens before any creation POST. Put checklist content in the
description when needed. When a creation payload supplies `assignee`, the
readback must report that exact login; a missing or different assignee is
`UnknownOutcome`, never a silent success.

## Description and checklist edit

`edit-meta --issue <LEL-KEY> [--fields <ids>] [--checklist-field customfield_<digits>]`
is a read-only discovery step. It returns the issue's editmeta operations, the
current description and checklist values, a `currentHash`, and
`checklistCandidates` discovered from editmeta (optional string arrays named
`Checklist`, excluding labels and text projections). Pass the same `--checklist-field`
values you intend to clear, because the hash covers exactly `description` plus
those fields. A requested checklist field that editmeta does not identify as a
candidate is refused.

`edit` is a two-phase write for exactly two targets:

```text
t-jira edit --op-id <ID> --issue <LEL-KEY> --expected-hash <HASH> \
  (--description <TEXT> | --description-file <PATH>) \
  [--clear-checklist customfield_<digits> ...]
```

The plan re-reads the issue and editmeta and refuses, before any mutation, a
changed `--expected-hash`, an unrelated custom field, an unsupported
editmeta/issue shape, or a status or parent that differs from the plan guard. It
requires a `set` operation in editmeta for every target field. The confirmation
digest binds the issue, the old and target hashes, the exact changes, and the
status/parent guard; `confirm` revalidates that digest and scope. After
`PUT /rest/api/2/issue/{key}` the CLI requires the readback projection to
include every planned field, verifies the description text exactly, and checks
that every cleared checklist field reads back empty; a missing or unsupported
readback field stays Unknown. Assignment, summary, and arbitrary field edits are
outside the supported operation projection and are refused. On an unknown
outcome, `status` reports local state. `resume` reads Jira and marks the edit
Completed only if the confirmed target hash, changes and status/parent guard
match. It never dispatches a second edit.

## Transport safety

Dell renders the Lenovo argv once for the `powershell` dialect. Values that
cannot travel inside the double-quoted launcher (double quotes, CR/LF, NUL) are
carried as base64 env assignments inside the same script; a rendered command
above the safe size refuses with `bridge_command_too_large`. File inputs
(`comment --fragments`, `create-subtask --file`) are staged onto the shared LAN
folder and rewritten to their Lenovo path; without both shared folders the call
refuses with `input_staging_required` before publishing. Never place a token,
cookie, or secret in argv, a staged file, a receipt, or the queue.

Exit codes are unchanged: `0` success, `1` operational failure/unknown, `2`
invalid request or bridge configuration, `6` incomplete result. A bridge wait
expiry is `state: "Unknown"` with exit `1` and same-id `status`/`resume` (or
`fetch`) actions; it is never completion. Worker stdout with exit `124` or
`timed_out: true` is never success. See
[exact wait, timeout, and response-loss recovery](#exact-wait-timeout-and-response-loss-recovery)
for the original-`job_id` recovery contract.

Set `NODE_USE_SYSTEM_CA=1` in the Node environment that executes the CLI
(the launcher does this) so the corporate CA resolves from the host store; TLS verification stays enabled.
See `docs/jira-protocol.md` for Spirit and legacy session requirements.

## Local evaluation

Run `scripts/t-jira-eval.mjs` explicitly for offline evaluation; its optional
output and baseline paths are local. Calls append metadata to
`~/.config/task-runner/logs/t-jira.jsonl` by default (`T_JIRA_LOG_FILE`
overrides; records include `mode` and `job_id`). Operation and chunk locations
can be overridden with `T_JIRA_STATE_DIR` and `T_JIRA_CHUNK_DIR`; Dell transport
recovery state uses `T_JIRA_BRIDGE_STATE_DIR` (default `~/.t-jira/bridge`).

Offline coverage: `node --test tests/t_jira/` and
`python -m unittest discover -s tests/lan_bridge -p "test_t_jira_bridge_transport.py" -v`.
No test reaches Jira or a second host.

## Managed HTTP authentication (opt-in)

See [managed HTTP login](t-jira-auth.md) for the local Lenovo provider contract, secure session storage and same-operation recovery. This route is experimental until operator-backed ID Hub acceptance; the current manual/Spirit selection remains unchanged by default. A pause recorded before the OTP slice can be resumed once with `t-jira auth-login --mode bridge --confirm-legacy-pause` (see [single-use recovery](t-jira-auth-otp.md#single-use-recovery-of-a-pre-upgrade-pause)); unconfirmed bridge login and every bridge `auth-close` stay refused.

The managed `auth-check` is available on the configured signed route:
`t-jira auth-check --mode bridge` (from Dell) relays one `auth-check --mode
lenovo-local` job to Lenovo and returns only its auth evidence. Success keeps
`ok: true`, `outcome: "authenticated"`, `verified: true`, `expiresAt`, and any
additional receipt evidence fields (for example worker epoch/binding evidence)
plus the bridge `mode` and original `job_id`; no session cookie, password, OTP
or enrollment URI travels through the job or receipt. A receipt top-level
`state` (such as readiness `"Ready"`) is evidence only and is never treated as
a Jira operation state that turns auth success into a failure.

Typed auth failures (`JIRA_AUTH_REQUIRED`, `JIRA_AUTH_BUSY`,
`JIRA_AUTH_WORKER_CHANGED`, and the other `JIRA_AUTH_*` codes) preserve their
machine-readable `error` (including allowlisted diagnostic `stage`/`reason`),
`hint`, and `next_actions`; they exit `1` and are never retried automatically.
For `JIRA_AUTH_REQUIRED` with no operation, the single next action is the
operator action `auth-login --mode lenovo-local`; the 2FA code is entered only
in the Lenovo terminal. When the managed session is busy, `JIRA_AUTH_BUSY` means
the operator's active auth command is still running: wait for it to finish and
do not start a parallel login or retry loop. Only one operator login request is
issued while concurrent agents wait for that session.

After an operator login, verify rather than assume: run `t-jira auth-check`
(`--mode lenovo-local` on Lenovo or `--mode bridge` from Dell) and keep only
the returned `verified`/`expiresAt` (or typed error), then repeat the
interrupted safe read. For an unknown write, use `status` then `resume` with
the original `--op-id` (and original `job_id` if one was assigned); never send
a second `confirm` or replay the write. If session binding/epoch changed,
`JIRA_AUTH_WORKER_CHANGED` is a typed refusal from the local provider: verify
the worker binding is stable and run the local login again, then repeat
`auth-check` and the safe read.

## Standby broker recovery after a worker epoch

This recovery applies only to the legacy memory broker. When the installed
runtime ships the owner-only readable session file, an unexpired session
survives a normal worker restart and no standby task is needed.

The opt-in managed/OTP route needs the standby memory broker
(`task-runner-jira-standby`) running on Lenovo outside any worker job, once per
worker epoch; a worker job's Job Object kills descendants when the job seals
(see [local OTP setup](t-jira-auth-otp.md)). A concurrency readiness check can
report `Ready` from the existing task registration while that task is
unavailable after the worker epoch rotates. `Ready` is definition-level
readiness only: it is not proof that the standby is serving or that a managed
request will succeed.

Recovery is one explicit, operator-authorized local action on Lenovo:

```powershell
Start-ScheduledTask -TaskName task-runner-jira-standby
```

Run it only in an interactive Lenovo operator session. Readiness output, a
bridge call, or a worker job is never authorization for this start. Do not
restart it from Dell or as part of a worker job, and do not create a second
standby or a parallel broker.

After the start, verify both readiness and authentication instead of assuming
them: repeat the selected readiness check and run `t-jira auth-check`
(`--mode lenovo-local` on Lenovo or `--mode bridge` from Dell), keeping only
the returned `verified`/`expiresAt` (and any epoch/binding evidence) or typed
outcome. A started task, a `Ready` report, or a present session file alone is
not auth evidence. Then repeat one safe read and require a successful receipt;
on timeout/loss keep the original job id and use the same-id recovery above,
and on `JIRA_AUTH_REQUIRED`/`JIRA_AUTH_BUSY`/`JIRA_AUTH_WORKER_CHANGED` follow
the returned machine-readable next action instead of retrying a write.

The managed transport queues requests in call order within one client.
Avoid concurrent commands against the same session. If you see
`JIRA_AUTH_BUSY`, let the current operation finish. The default 600 s
batch worker budget covers the whole job. A Dell wait can expire earlier.

An interrupted or unknown managed request never gets a new write. Keep the
original `--op-id` (and `job_id` when one was assigned) and use `status` then
`resume`; `--job-id <32hex>` re-reads only a job this Dell state published for
the same request. A planning 401 keeps `error.phase: "planning"` and
`error.mutation: "not_attempted"`.

## Temporary Routing Exceptions

Protected by default. See [docs/routing.md](routing.md) for full `routing` CLI invocations, `--user-authorized` rules, and post-operation `enable` + `status` cleanup.
