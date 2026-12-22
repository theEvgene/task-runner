# Auto-merge control

Use [t-gitlab](t-gitlab.md) for all agent-facing commands, and [skills/t-gitlab/SKILL.md](../skills/t-gitlab/SKILL.md) for resolver setup and route boundaries.

## Runtime, schedule, and state

The auto-merge runtime is Lenovo-only (`lenovo_only` if control runs off the Lenovo Windows host). `enable` registers one Windows Task Scheduler task named `t-gitlab-auto-merge`, owned by this runtime (`t-gitlab-auto-merge-runtime/1`).

- The task has one repeating `TimeTrigger` every five minutes (`PT5M`), runs as the current Windows user with `InteractiveToken` and `LeastPrivilege`, so that interactive Lenovo user must be logged on for scheduled ticks to run.
- Settings use `IgnoreNew` (no overlapping ticks), a 10-minute execution limit, and restart-on-failure up to 3 times. The task action runs one local engine tick against the SQLite store.
- There are no webhooks and no long-running poller: work happens only in the five-minute local task ticks or an explicit `sync` control action.

State is SQLite, defaulting to `~/.config/task-runner/t-gitlab-auto.sqlite3`. Overrides: `T_GITLAB_AUTO_STORE` or `T_GITLAB_AUTO_DB`, or `T_GITLAB_STATE_DIR` (store directory). Rows and history are scoped by configured host, project, and pinned GitLab `user_id`; switching scope isolates tracked rows and history. `status` reports `last_tick` as a compact, bounded, profile-fingerprinted summary; stale feedback is reset when the profile changes. `list` returns at most 100 rows plus `count`, `returned`, `omitted`, and `truncated`.

## CLI actions and bridge behavior

`t-gitlab auto-merge <action>` takes one positional action:

- `enable --host <HOST> --project <GROUP/PROJECT> [--target-branch <BRANCH>] [--observe-only] [--resolve-discussions]`
- `disable`, `status`, `list`, `sync`
- `history [--limit <1-500>]` (default 50)
- `exclude --url <MR_URL>`, `include --url <MR_URL>`
- `unpause --url <MR_URL>` (write; requires `--op-id <OP_ID>` for idempotent recovery)

`--target-branch` is optional; the runtime defaults it to `main` when omitted. `--observe-only` and `--resolve-discussions` are boolean switches for `enable` only. Action-inappropriate options fail with `unexpected_auto_merge_option`; invalid actions fail with `invalid_auto_merge_action`; missing required options and invalid values fail offline before any queue or runtime access.

From Dell, writes execute through the signed LAN bridge: one validated `control(action, params)` call is sent to Lenovo, where the runtime executes it. `--plan` / `--dry-run` and `validate --target-command auto-merge ...` run completely offline and return validated action/parameters without queue publication. Use `--op-id <OP_ID>` on writes. Repeating the same request with the same `--op-id` returns the saved result without a duplicate control call; a different payload with that `--op-id` is rejected (`op_id_request_mismatch`). Unknown/in-progress local op-ids without a saved result refuse another control call (`auto_merge_recovery_required`), terminal failures return `op_id_terminal_failure`, and `status --op-id <OP_ID>` / `resume --op-id <OP_ID>` inspect or recover an interrupted bridge job.

## Eligibility and mutation rules

Each normal tick discovers opened MRs authored by the pinned active GitLab user in the configured host/project and target branch (Draft MRs are discovered and marked ineligible), verifies the active `/user` id still matches, and fails closed on incomplete pagination (`discovery_incomplete`, no reconcile or mutations). A row is eligible only when it is open, owned, targets the configured branch, is not Draft/WIP (including `Draft:`/`WIP:` titles), and has no conflicts with a known readable merge state. Excluded rows, merged rows, absent rows, and rows paused for reasons other than recoverable legacy `sha_changed`/`threads_changed` are skipped. An unseen off-target MR with no stored SHA and no pending marker is skipped as `target_mismatch` without pausing or writing; an already-tracked MR whose target branch changes pauses as `target_drift`.

- **Approvals and SHA:** On corporate hosts, approval evidence comes from DevPlatform pinned to the exact current head SHA, and a SHA-bound external DevPlatform reviewer remains mandatory. A valid approver must not be the MR author or the active GitLab user; if `approvals_left` is present it must be `0`. Author/self approval is not enough. Auto-merge does not read GitLab's `/approval_state` native approval rules; native GitLab merge enforcement is unchanged.
- **CI and SHA:** CI passes only when the latest pipeline for the exact head SHA has comprehensive pagination, its pipeline detail matches pipeline id and head SHA, and status kind is `passed`.
- **Merge:** Merge requires eligible, approved, passing CI, mergeable native state, no `need_rebase`, and no open resolvable threads. Native GitLab merge enforcement remains unchanged. The guarded merge uses `expected_sha`, `squash=true`, `remove_source_branch=false`, and verifies readback is `merged` with the same SHA.
- **Rebase:** Rebase runs only when native `detailed_merge_status` is `need_rebase`; fresh preflight requires both the stored snapshot and fresh inspect to report `need_rebase`. A verified rebase does not merge in the same mutation; the MR is re-evaluated with fresh SHA/approval/CI on a later tick. Reset approvals block merge again.
- **Threads and snapshots:** There is no separate snapshot flag: SHA/target/thread snapshots are always verified. Inspect records SHA, target branch, and digests of resolvable discussions (`all` for drift detection, `open` unresolved subset). Across ticks, a changed SHA after a push or a changed resolvable-thread snapshot is refreshed automatically with one waiting cycle (see below); target drift pauses the row (`target_drift`). A `threads_changed` pause remains for thread drift detected during pre-mutation checks or tied to an unresolved pending marker and is not cleared by automatic refresh. Unresolved resolvable threads block merge unless `enable --resolve-discussions` was given as an explicit opt-in; resolution then runs sequentially after approval, rechecking enabled/excluded/manual-lock guards and fresh snapshot preflight before each thread, and verifies readback. Resolution is never on by default.
- **Residual concurrency risk:** Snapshots are verified fresh before every mutation and read back afterward, but GitLab exposes no atomic conditional write. Concurrent changes between the final read and the GitLab mutation cannot be fully eliminated. An uncertain mutation leaves a durable pending marker; the next eligible tick checks the outcome for active rows before any retry, and unexpected SHA/target/thread changes or an unknown pending action pause the row (`unexpected_change` or `unknown_pending`, with invalid snapshots/provider state producing `unexpected_snapshot`/`unexpected_state`). A pending marker prevents implicit snapshot refresh: pending rows keep the marker intact and are never refreshed, resumed, or merged implicitly by the refresh path. `auto_observe_only`, `auto_resolve_not_enabled`, and `auto_not_ready` guard refusals remain intact.

## Automatic snapshot refresh, waiting cycle, and legacy recovery

A push changes an MR's head SHA, and discussion activity can change a resolvable-thread snapshot without operator action. When a tick sees a new SHA or changed thread snapshot for an otherwise eligible active row whose target branch matches and that has no pending mutation marker, it does not pause the row: it refreshes the stored SHA and thread snapshot, records one waiting cycle, and performs no mutation for that MR on that tick. On a later tick with the refreshed snapshot stable, the normal eligibility flow re-evaluates fresh approval, CI, mergeability, and thread evidence pinned to that SHA and thread snapshot; if another push or thread change moves the snapshot again, the one-cycle wait restarts for the newest snapshot. Target drift still pauses the row (`target_drift`); pre-mutation drift checks and pending-marker drift guards still pause under `threads_changed`/`unexpected_change` as appropriate.

Rows left paused by an earlier runtime with the legacy `sha_changed` or `threads_changed` reason recover automatically on the first eligible tick with unchanged target, no pending write, and a valid current snapshot: the stored baseline is refreshed, the pause clears, and one waiting cycle is recorded before normal eligibility resumes. Legacy recovery performs no GitLab mutation; exclusions and other pause reasons remain in effect.

## Observe-only, switching on/off, and recovery

`enable` pins the active Lenovo GitLab user id and refuses a changed identity while enabled (`provider_identity_changed`). Repeating the same enable profile is a no-op; changing options updates config/task ownership. A foreign task named `t-gitlab-auto-merge` is refused (`task_ownership_conflict`).

`--observe-only` makes each tick discover and inspect matching MRs and record `observed` events and last-tick feedback only: no state reconciliation, per-MR locks, or GitLab mutations. Switch modes by repeating `enable` with the desired `--observe-only` / `--resolve-discussions` options and a fresh `--op-id` (while enabled, a different active GitLab user id is still refused). `disable` persists `enabled=false` first, then removes only the runtime-owned task and verifies removal; scheduler failures remain structured (`task_readback_mismatch`, `task_removal_unverified`).

Only active rows with pending writes receive automatic readback. A verified merge marks the row merged. If the operation did not apply, the engine clears its marker. Unexpected changes can pause the row. A paused row with a pending marker stays paused, including when its reason is `sha_changed` or `threads_changed`. The engine preserves the marker and skips both readback and refresh for that row. Inspect it with `list` and `history`. `exclude` and `include` only toggle exclusion.

After manually verifying the current MR state in GitLab, an operator can explicitly reset a row paused for `unexpected_snapshot`, `unexpected_state`, `unexpected_change`, or `unknown_pending` with `t-gitlab auto-merge unpause --url <MR_URL> --op-id <OP_ID>`. This is the only manual unpause action; it returns the row to active for fresh inspection on the next eligible tick and clears the pause state including any durable pending marker. It does not itself mutate GitLab, retry the pending action, or clear other pause reasons; use it only after checking whether the interrupted action applied.

For interrupted control calls, use `status --op-id <OP_ID>` and `resume --op-id <OP_ID>` to avoid duplicate calls.

## Retention, manual operations, and locks

Absent rows are reconciled from complete discovery: an MR missing from discovery gets `absent_since`, and after 7 days (`604800` seconds) continuously absent its row and history are purged; reappearance clears `absent_since`. History is capped at 200 events per MR and 2000 events total.

Ordinary manual operations remain separate, unchanged `t-gitlab` commands (for example `overview`, `merge-mr`, `discussions`, `reply`, `resolve`). Manual per-MR locks are owned by the storage/runtime lock layer, not a separate CLI action. Real (non-plan) CLI MR writes for `reply`, `resolve`, `comment-line`, `set-draft`, `close-mr`, `append-image`, `approve`, `rebase`, and `merge-mr` acquire the per-MR manual lock on Lenovo.

Locks are cross-process OS file locks keyed by SHA-256 of the canonical MR URL (`<digest>.manual.lock` and `<digest>.auto.lock`) under `T_GITLAB_AUTO_LOCK_DIR` or `T_GITLAB_STATE_DIR/auto-locks` (default `~/.config/task-runner/auto-locks`). Manual locks are priority locks, wait up to 120 seconds for an active automatic operation, and can nest; automatic locks are non-blocking and skip with `manual_lock` when a manual lock is present. The OS releases locks if a holder crashes, and a manual-lock failure returns `mr_lock_unavailable`.

## Offline command search (`search`)

`t-gitlab search --query <INTENT> [--limit <1-50>]` is a local command (`kind=local`, no `--plan`) that runs fully offline without auth, bridge config, queue access, or a GitLab client. It searches the live `COMMAND_SPECS` using a bilingual English/Russian in-memory FTS5 index and returns the `t-gitlab/1` payload with ranked `results` (`command`, `description`, `help`) and `next_actions`. Default `--limit` is 5. Empty/whitespace queries fail with `invalid_search_query`, out-of-range/non-integer limits with `invalid_search_limit`, and a missing search module with `search_unavailable`; no match returns `ok: true` with empty results and help/workflows next actions.

## PowerShell examples (resolver-discovered CLI)

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-gitlab') -Force -ErrorAction Stop
$skillDir = if (@($link.Target)[0]) { [string]@($link.Target)[0] } else { $link.FullName }
. (Join-Path $skillDir 'scripts\resolve.ps1')
```

```powershell
& $py -X utf8 $cli search --query "merge request discussions" --limit 5
& $py -X utf8 $cli auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --plan
& $py -X utf8 $cli validate --target-command auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --observe-only
& $py -X utf8 $cli auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --op-id <OP_ID>
& $py -X utf8 $cli auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --resolve-discussions --op-id <OP_ID>
& $py -X utf8 $cli auto-merge exclude --url <MR_URL> --op-id <OP_ID>
& $py -X utf8 $cli auto-merge include --url <MR_URL> --op-id <OP_ID>
& $py -X utf8 $cli auto-merge unpause --url <MR_URL> --plan
& $py -X utf8 $cli auto-merge unpause --url <MR_URL> --op-id <OP_ID>
& $py -X utf8 $cli auto-merge sync --op-id <OP_ID>
& $py -X utf8 $cli auto-merge status --op-id <OP_ID>
& $py -X utf8 $cli auto-merge list
& $py -X utf8 $cli auto-merge history --limit 20
& $py -X utf8 $cli auto-merge disable --op-id <OP_ID>
```
