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

The CLI accepts no credential flags and writes no credential files. For
production, the only Jira Cookie header source is the verified owner-provided
Lenovo file below. No environment cookie fallback is allowed. Supply
`JIRA_ATL_TOKEN` from the same session separately only for assignment.

Launch every Node invocation with `NODE_USE_SYSTEM_CA=1` in the environment
(POSIX shells: prefix `NODE_USE_SYSTEM_CA=1 node ...`) so the corporate chain
resolves from the host system store. TLS verification stays enabled:
`NODE_TLS_REJECT_UNAUTHORIZED` is never set to `0`, `rejectUnauthorized` is
never disabled, and no error handling is added around it.

### Lenovo owner-provided cookie file (local process only)

On Lenovo the owner provides the session cookie as a file rather than typed
text: shortcut `Documents\performance\task-runner\jira-cookie*.lnk` points at
`%LOCALAPPDATA%\LanTaskRunnerData\private\jira-cookie.txt`. Read it only on the
host that already holds it (a Lenovo-local run, or the Lenovo worker process
for a signed-queue run). Keep its bytes out of command files, plans, receipts,
queue payloads, logs, and the repository, and never print them.

Discover both ends without a username and without launching the shortcut:

```powershell
$profile = [Environment]::GetFolderPath('UserProfile')
$linkDir = Join-Path $profile 'Documents\performance\task-runner'
$localAppData = [Environment]::GetFolderPath('LocalApplicationData')
$expected = Join-Path $localAppData 'LanTaskRunnerData\private\jira-cookie.txt'
```

List `$linkDir\jira-cookie*.lnk`, read each link target through
`WScript.Shell` `CreateShortcut(...).TargetPath` (read-only metadata; do not
invoke or double-click the link, and inspect only its metadata),
and proceed only when the resolved target equals `$expected` and that file
exists. With several matches prefer the one targeting `$expected`; with no
match there, stop and report cookie discovery as unverified.

The local CLI performs this discovery automatically immediately before
constructing its Jira transport. It opens only the verified regular local file,
reads a bounded UTF-8 Cookie header, and never modifies the file or
`JIRA_SESSION_COOKIE`. Each new network invocation, including a signed worker
invocation, reads the current file; an inherited environment value is ignored.
No worker restart or manual export is required.

Missing, empty, unreadable, invalid or unverifiable files fail before HTTP with
exit 1 and a typed `JIRA_SESSION_MISSING`, `JIRA_SESSION_EMPTY`,
`JIRA_SESSION_UNREADABLE`, `JIRA_SESSION_INVALID` or
`JIRA_SESSION_UNVERIFIED` receipt and Lenovo-local recovery hint. Restore the
owner-provided file and shortcut; do not copy credentials to Dell. For an
existing write, recover the original operation using status/resume, never
resubmit blindly. Offline help, validation and local stored results need no
session. Synthetic fixture credentials in `JIRA_SESSION_COOKIE` are accepted
only with `JIRA_PROTOCOL_TEST_MODE=1` and an explicit HTTP(S) loopback
`JIRA_BASE_URL`. `JIRA_ATL_TOKEN` is not loaded from the cookie file.
TLS verification stays enabled as above.

Production is pinned to `https://jira3.tcsbank.ru`. Fixture mode
(`JIRA_PROTOCOL_TEST_MODE=1`) requires an explicit HTTP(S) loopback
`JIRA_BASE_URL` (`localhost`, `127.0.0.1`, or `::1`). This keeps a real
session cookie from being routed to an arbitrary or cleartext remote origin.
HTTP 401 and 403 are final policy denials; the client does not switch protocols
or retry them.

Receipts never include the cookie, `atl_token`, Quick Create `formToken`, raw
request headers, or the Quick Create field HTML that can contain hidden state.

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
