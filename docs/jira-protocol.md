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

The CLI accepts no credential flags. The signed queue and Dell never receive a
Jira credential. All reads and writes use the same HTTP transport; the
explicit local Lenovo setting `T_JIRA_HTTP_AUTH` selects exactly one source.

- `bearer` (default): authenticate the actual worker's DevPlatform profile.
  Set an absolute trusted local `T_JIRA_DP_EXE` or use the controlled absolute
  PATH. The existing `dp auth print-token` command supplies the token through a
  private bounded subprocess, never through argv, logs, receipts or a file.
  It is not a Jira operation executor. No login is initiated automatically.
- `managed`: use the existing [managed ID Hub session](t-jira-auth.md) and its
  owner-protected local profile and memory broker. No Spirit requirement.
- `manual`: explicit transitional compatibility with the Lenovo-provisioned
  `T_JIRA_LEGACY_SESSION_COOKIE` (optional `T_JIRA_LEGACY_ATL_TOKEN`). Cookie
  presence never selects the mode.

No automatic fallback or credential file discovery. Remove the retired
`T_JIRA_READ_EXECUTOR` selector. New plans bind op-id, executor (mode), jira3 and
the original digest. Confirm/resume require that same mode. Unbound historical
and retired `spirit` plugin plans expose local status only and refuse
`JIRA_EXECUTOR_MISMATCH` before dispatch. Recover uncertain operations by
readback, never by repeating a mutation. Help, validation, local status and
cached confirmation remain credential-free.

Bearer requests refuse redirects. Managed/manual retain the proven same-origin
HTTP behavior, with no replay of a redirected mutation. Foreign origins are
always refused; known managed login responses invalidate the local session.
HTTP 401 and 403 do not trigger automatic fallback. Production uses only
`https://jira3.tcsbank.ru`.

Launch Node with `NODE_USE_SYSTEM_CA=1` so the corporate chain resolves from
the host system store. TLS verification stays enabled. `JIRA_TEST_TOKEN` is
synthetic fixture input only; explicit `JIRA_PROTOCOL_TEST_MODE=1` and HTTP(S)
loopback `JIRA_BASE_URL` are mandatory. Fixture mode ignores production auth
settings and never opens a broker or resolves dp.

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
