# Jira protocol and Lenovo session

Use [t-jira](t-jira.md) for Jira commands and [signed transport](lenovo-hosted-scripts.md) for requests from Dell.

## Fixed observed context

| Item                        |                          Observed value |
| --------------------------- | --------------------------------------: |
| Jira                        | `https://jira3.tcsbank.ru`, Jira 8.20.7 |
| LEL project                 |                   key `LEL`, id `10848` |
| LEL Epic issue type         |                                 `10000` |
| LEL Service Team Kanban IVK |                     rapid view `298290` |

The capture directly observed board data and project workflow discovery. The
downloaded Jira client code established the details, per-issue transition,
`transitionAndRank`, Quick Create, and assignment-action shapes. No business
write was performed while producing the captures. For that reason every CLI
write has a read-only planning invocation, an exact confirmation digest, and a
post-write readback. A failed readback or unreadable 2xx mutation response is
`UnknownOutcome`, never permission to retry automatically. Archive client code
also establishes issue-key-specific
`GET /rest/api/2/issue/{key}?fields=...` and
`/xboard/issue/matchesBoard`. The `extract` command additionally uses the Jira
Server 8.20 REST issue and comment collection contracts. Those exact full-read
requests were not captured against this instance, so receipts preserve that
provenance and keep server-rendered UI, Wiki, remote links, and attachment
bodies outside the claimed scope.

## Session inputs

The CLI accepts no credential flags and does not discover or read local
credential files. The signed queue and Dell never receive a Jira credential.

### Spirit reads (default)

On Lenovo, provision the Jira plugin and authenticate the Spirit profile of the
actual signed worker account. Set an absolute trusted local `T_JIRA_DP_EXE`
or make `dp.exe` available in the worker's controlled absolute PATH. The read
executor resolves that executable once per invocation and uses argv, no shell,
closed stdin, bounded output and timeout. It sets `DP_NO_WARNINGS=true`, removes
inherited `JIRA_TOKEN` and legacy session variables, and pins `--jira-instance jira3`.
It never obtains a DevPlatform Bearer token for Jira, starts an interactive
login, updates a plugin or falls back on a failed read.

`read-fields` uses `dp jira issue --jira-instance jira3 --key <KEY> --raw`
and projects only requested fields, preserving observed empty vs unobserved
values. `search` uses `dp jira jql_search --jira-instance jira3` with the
validated JQL, offset, page limit and selected fields. Existing completeness
and chunking contracts remain. Invalid JSON, timeouts and permission/session
failures return typed `JIRA_SPIRIT_*` diagnostics without raw subprocess output.

### Explicit legacy executor (migration boundary)

Writes, their planning and recovery, and `extract` / `siblings` still use the
existing Jira HTTP protocol until Spirit equivalents have passed live parity
and recovery acceptance. The owner must explicitly provision the Lenovo
worker process with `T_JIRA_LEGACY_SESSION_COOKIE` and, for assignment when
required, the same-session `T_JIRA_LEGACY_ATL_TOKEN`. These values are not
loaded from files, sent via the queue or printed. Do not copy fixture credentials
into production. `T_JIRA_READ_EXECUTOR=legacy` selects that same executor for
reads explicitly; it is not a fallback. Missing credentials refuse the operation.
Restore the session on Lenovo and recover any existing write with its original
operation ID. No migration of unverified write semantics is implied.

Launch every Node invocation with `NODE_USE_SYSTEM_CA=1` in the environment
so the corporate chain resolves from the host system store. TLS verification stays enabled.
Production is pinned to `https://jira3.tcsbank.ru`. Synthetic
`JIRA_SESSION_COOKIE` and `JIRA_ATL_TOKEN` are fixture-only and require
`JIRA_PROTOCOL_TEST_MODE=1` and an explicit HTTP(S) loopback `JIRA_BASE_URL`.
HTTP 401 and 403 are final denials for the legacy transport.

Receipts never include credentials, raw request headers or hidden form state.

## Command contracts

Use `t-jira --help --json`, per-command help, and `workflows` for the current
arguments. See [selected fields](jira-protocol-read-fields.md), [single
subtasks](jira-protocol-subtasks.md), [batch subtasks](jira-protocol-batch.md),
and [verification evidence](jira-protocol-handoff.md) for command behavior.

## Status transitions

`transition-to-status` plans against the live issue: the current status, the
form-free transitions currently offered by that issue, and (for a name) the
unique entry in `/rest/api/2/status`. It does not require the target or an
intermediate status to be on rapid view `298290`; board membership is not a
workflow precondition. A numeric `--status` needs no catalog lookup:
reachability comes only from the transitions the issue actually offers, and an
ambiguous name still stops the plan.

Status-based direct and `--via` steps dispatch `POST
/rest/api/2/issue/{key}/transitions` with the observed transition id, then
verify the new status by key-specific readback. The explicit single-step
`transition --target-column` command keeps the board-column checks and
`PUT /rest/greenhopper/1.0/xboard/transitionAndRank` behavior.

An ordered route re-discovers each next status live. If a later transition is
missing, the route stops after the already verified steps and records the
verified step results; it never guesses a further edge or replays a write.
Pending plans created before this contract keep their stored dispatch behavior
for board-column transitions, and a plan that cannot be read safely under the
current live state fails stale before any mutation.

## Idempotent ensure and creation guards

`ensure` reuses the existing assignment and status-route plans under one
`--op-id`. Planning reads the issue status/assignee, skips targets already
satisfied, and resolves `--assignee me` through the read-only
`GET /rest/api/2/myself` response. A fully satisfied request publishes a
`Completed` no-op receipt (`writes: 0`). Otherwise the confirmation digest binds
the issue, resolved assignee, and status-route confirmation. Confirm runs only
the needed assignment and transition steps, writes durable intent/result
records around each write, and verifies the final status id and assignee by
readback. Resume with the same op-id reconciles live state and continues only
unattempted steps; recorded pending intents are never replayed.

Creation payloads for `create-subtask` (single and batch) and
`create-backlog-issue` reject checklist and engineering-hour/time-estimate
fields offline and against live create metadata (field id, name, label, key,
and schema patterns) before any creation POST. Creation readback requests and
reports `assignee`; when the payload supplied an expected assignee, the exact
login must match or the outcome stays ambiguous/Unknown.
