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

### One executor for all operations (Spirit by default)

On Lenovo, authenticate the Spirit Jira profile of the actual signed worker
account. Set an absolute trusted local `T_JIRA_DP_EXE` or make `dp.exe`
available in the controlled absolute PATH. The executor resolves the executable
once per invocation, uses argv (no shell), closed stdin, bounded output and
time, and pins `--jira-instance jira3`. It sets `DP_NO_WARNINGS=true` and
removes inherited Jira token and session variables. It never obtains a
DevPlatform Bearer token for Jira, starts an interactive login, updates a
plugin, or falls back after an error.

`T_JIRA_EXECUTOR=spirit` is the default for **all** network operations,
including planning, confirmation and read-only recovery. The prior
`T_JIRA_READ_EXECUTOR` setting is a compatibility alias for the global
selection; conflicting settings refuse. A new Spirit plan binds its operation
ID, executor, instance and original plan digest into the confirmation.
A confirmed or unknown operation never changes executor. Local help,
validation, status and cached results need no session.

### Spirit capabilities and acceptance boundary

| Operation | Native Spirit route / boundary |
| --- | --- |
| `read-fields`, `search` | `issue --raw`, `jql_search`; original projection, paging and chunks. These commands were observed on Lenovo. |
| Single and batch `create-subtask` | Candidate `create --show-meta`, `create --parent`, raw issue readback. Require a complete LEL project/type/required-field catalog; no guessed type or field. |
| `assign` | Candidate `update --assignee`, raw issue readback; no ATL token. |
| `comment` | Candidate `comment --text`; require complete embedded comments, then exactly one new exact body after acknowledged dispatch. Lost acknowledgment without a recorded id remains unknown. |
| `transition-to-status` (numeric IDs, including ordered `--via`) | Candidate `workflow available/move`; require explicit form-free evidence and verify every step. |
| `extract`, `siblings` | Raw issue resources; incomplete comment collections refuse, and extract explicitly marks full-field parity unverified. |
| `create-backlog-issue`, `flag`, board-column `transition`, named-status route | No verified Spirit equivalent for board/backlog placement, rank, combined flag+comment or full status catalog. Refuse before mutation with `JIRA_SPIRIT_CAPABILITY_UNAVAILABLE`. Do not substitute status-only moves or separate unverified writes. |

The write commands above are candidates from the recorded Spirit help, not
live observations. The create-metadata and workflow response shapes must pass
the strict adapters and be verified on the actual worker. The existing
operation store retains confirmation, dispatch marker, created key, per-item
batch journal and readback. Nonzero write exits (including plugin exit 2),
timeouts or malformed results remain uncertain. Handoff paths are logical
operation contracts when using Spirit; HTTP status is unknown, not an observed
HTTP response. No write retries, credential fallback or duplicate creation are
authorized by an uncertain result.

### Explicit compatibility executor

For historical HTTP plans or operations whose native capability is not yet
verified, the owner may deliberately select `T_JIRA_EXECUTOR=legacy` on Lenovo.
This optional route uses `T_JIRA_LEGACY_SESSION_COOKIE` and, for assignment when
required, the same-session `T_JIRA_LEGACY_ATL_TOKEN` from the worker environment.
It is never selected by credential presence or by a failed Spirit call. No
credential file is read. An older unbound plan belongs to that historical
executor; inspect its original operation ID and never resubmit an unknown
write. No credentials enter Dell, the queue, output, or Git.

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
