# t-jira

`scripts/t-jira.mjs` is the Jira CLI. It runs directly on Lenovo (credentials,
operation state, input files and chunks local) and is the Dell entry to that
same CLI through the existing signed LAN queue. Dell never receives a Jira
session: it sends one rendered command and reads the authenticated receipt.

Use `--help --json`, per-command help, and `workflows` to discover the current
surface. To validate selected fields before reading an issue, use `validate`; help, `workflows`, and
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
result chunks), `wait_seconds` (600), `poll_seconds` (30),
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

## Workflows

1. **Read**: `read-fields --issue LEL-1 --fields summary,status` (also
   `extract`, `siblings`, `search`). Results that exceed the envelope are stored
   as chunks; with both shared folders configured, `read-chunk` reads the same
   chunk on Dell. Without them the receipt reports the chunk handle and the
   chunk stays Lenovo-local.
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
expiry is `state: "Unknown"` with exit `1` and same-id `status`/`resume`
actions; it is never completion.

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
the returned `verified`/`expiresAt` or typed outcome. A started task, a `Ready`
report, or a present session file alone is not auth evidence.

The managed transport queues requests in call order within one client.
Avoid concurrent commands against the same session. If you see
`JIRA_AUTH_BUSY`, let the current operation finish. The default 600 s
batch worker budget covers the whole job. A Dell wait can expire earlier.

An interrupted or unknown managed request never gets a new write. Keep the
original `--op-id` (and `job_id` when one was assigned) and use `status` then
`resume`; `--job-id <32hex>` re-reads only a job this Dell state published for
the same request. A planning 401 keeps `error.phase: "planning"` and
`error.mutation: "not_attempted"`.
