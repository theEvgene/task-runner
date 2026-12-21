# `t-gitlab` — Agent-First GitLab CLI over Signed LAN Bridge

`scripts/t-gitlab.py` provides an intent-oriented GitLab CLI designed for coding agents running on Dell while all corporate GitLab authentication (`dp glab api`) stays isolated on Lenovo behind the existing HMAC-signed LAN bridge (`scripts/lan_bridge/lan_bridge.py`).

## Security & Host Boundaries

### Add one local commit to an open MR

From a Dell checkout, run `t-gitlab apply-commit --url <MR_URL> --commit <LOCAL_COMMIT>`. Offline `--plan` resolves the commit. Execution verifies source project, branch, and head via Lenovo, fetches any missing head via signed first-import, prepares the change in an isolated clone, pushes with an exact lease, and confirms the new MR head. Requires the Lenovo SMB share path from Dell.

From the Dell project in cmd.exe, run the installed launcher.

```cmd
"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd" apply-commit --url <URL> --commit <commit>
```

Repeat the command with the original `--op-id` after an interrupted call. A completed operation returns its saved receipt. A pending branch publication reuses the original job. A conflict or an already-applied change stops before push.

### Read approval and merge evidence

Corporate approvers are read from DevPlatform and pinned to HEAD; see [approval authorization and recovery](t-gitlab-approvals.md). Corporate `approve` submits only through Spirit `POST https://devplatform.tcsbank.ru/api/v2/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}/approvals` with the dynamic confirmed active DevPlatform user UUID. There is no native GitLab `POST .../approve` or fallback for any host: unsupported hosts are blocked, including for `--plan` and recovery. Identity is verified via GitLab `/user`, then the pinned DevPlatform MR GET matching `User.attributes.preferredUsername`; a unique UUID from the last segment of `self` or `attributes.id` is required, and missing or conflicting UUID blocks before POST (no other MR fallback, no POST retry). Confirmation requires separate DevPlatform MR GET `lastCommitSha`, `Approval.sha`, `preferredUsername` AND ID, plus a fresh GitLab HEAD recheck; HTTP `201` and GitLab `approved_by` are not sufficient. Installed route, idempotent recovery without retry, and limitations (nested-group refusal, Spirit auth, no token logging) are in [t-gitlab-approvals.md](t-gitlab-approvals.md).

`overview` returns SHA-pinned `approval_evidence`, `mergeability`, and resolvable-only `discussions` (`total_discussions` = `resolvable_count`; `non_resolvable_count` separate; `next_actions` omits `discussions --unresolved` when known false). On head drift, re-read.

- **Auth on Lenovo only**: all GitLab REST calls execute via `dp glab api --hostname <host> --method <METHOD> <relative_path>` with `DP_NO_WARNINGS="true"` and a single proxy-strip retry on `127.0.0.1:9` refusal. Never place tokens or URLs with embedded credentials in Dell CLI inputs or the queue.
- **Fail-closed `--mode auto` on Dell**: default `--mode auto` always targets the signed LAN bridge and refuses live operations on Dell when LAN configuration is missing (`bridge_config_missing`, exit `2` actionable JSON) — never falling back to local `dp glab` even if `T_GITLAB_LOCAL=1` is set. Lenovo worker executions explicitly pass `--mode lenovo-local`; offline `--help`, `--help --json`, `workflows`, `validate`, `eval`, `--dry-run`, `status`, local `read-chunk`, and completed `resume` readback run without bridge config. `--plan` is only offline on commands that make no live reads; `transfer-review --plan` still reads live GitLab (`/user`, discussions) and in auto/bridge mode requires bridge configuration and shared staging even with `--input-file`.
- **Transport**: Dell builds one Lenovo argv rendered strictly with `scripts/dell_lan/shell_command.py` (`--dialect powershell`). Multiline/quote-heavy free text (`--body`, `--title`, `--description`) and uploaded images (`--image-file`) are staged onto the owner-provided SMB shared folder (`--shared-dell-dir` -> `--shared-lenovo-dir`), never interpolated inline.
- **No live writes from worker tests**: automated tests and `t-gitlab eval` use offline HTTP/CLI doubles and disposable local queues only. Manager owns live corporate GitLab acceptance on Lenovo against test branches/MRs.

## Select one named signed bridge target

Use `--target` to select a named signed bridge profile and retain its route for recovery. See [named bridge target selection](t-gitlab-bridge-targets.md) for configuration, conflict rules, and route recovery.

`t-gitlab status` shares its queue-metric calculation with `t-lan status` through `scripts/lan_bridge/queue_metrics.py` and flattens the same six top-level JSON keys for the concrete selected queue (`queue_depth`, `active_job_age_sec`, `pending_count`, `active_count`, `retained_count`, `measured_at`). The semantic contract is documented in [t-lan queue status metrics](t-lan.md#queue-status-metrics-ac2):

- `pending_count`, `active_count`, and `retained_count` are disjoint integer counts of unfinished records. `pending_count` counts published `jobs/` entries with no `claims/` record and no completed `results/` record; `active_count` counts published jobs with a matching claim, no completed result, and claim file mtime age at or below 600 s (protocol `MAX_EXECUTION_TIMEOUT_SECONDS`); `retained_count` counts unfinished claims not active: job-bound claims older than 600 s and unresolved orphan claims with no matching published job. A stale job-bound claim is retained but stays in `queue_depth`; an orphan claim is retained evidence only, never active and never added to `queue_depth`. The 600 s threshold is a metric heuristic based on claim file mtime only, not a liveness check or lease expiry/release rule.
- `queue_depth` is `pending_count + active_count` plus job-bound retained claims older than 600 s (all unfinished published jobs), excluding completed jobs even though their immutable job/claim history remains on disk and excluding orphan claims outside depth.
- `active_job_age_sec` is a non-negative float in seconds for the oldest active claim, derived from the claim file's mtime relative to the single `measured_at` instant (UTC ISO-8601, microsecond precision, `+00:00`); retained claims (stale job-bound or orphan) never contribute to age. `null` means there is no active claim or the queue state is unknown, not `0` seconds old.
- Scanning is bounded to 4096 total directory entries across `jobs/` and `claims/`, counting every entry including temporary and unrelated files; result existence is probed at most once per unique discovered id and `results/` history is never walked. Exceeding the 4096-entry limit returns the unknown-state object with `null` numeric metrics, never a false empty-queue `0` or partial counts. An unavailable, non-directory, incomplete, or unreadable queue also yields `null` numeric metrics; only a successfully observed readable empty queue reports zero counts, `queue_depth: 0`, and `active_job_age_sec: null`.

Status remains offline and read-only; metrics failure never changes its normal exit code or operation readback, and observation never alters locks, claims, leases, or recovery.

## Auto-merge control

`t-gitlab auto-merge <action>` controls Lenovo auto-merge (`enable`, `disable`, `status`, `list`, `history`, `exclude --url`, `include --url`, `sync`) through one signed bridge `control(action, params)` call with offline `--plan`/`validate` and `--op-id` recovery. See [auto-merge control](t-gitlab-auto-merge.md) for options, validation errors, examples, and manual lock ownership.

## Agent Discovery & Route Boundaries

Root `--help` and `--help --json` report the effective absolute path to the local JSONL call log (`log_file` in JSON). `--log-file` takes precedence over `T_GITLAB_LOG_FILE`, then the user default. Relative overrides resolve from the invocation's working directory. To read that log after switching directories, keep its absolute path in `$log` or copy the command printed by human help. Successful and failed calls, including help, append one record when the file is writable. After the PowerShell bootstrap below, get the path using the original call's working directory and log override:

```powershell
$logArgs = @() # For an explicit override use @('--log-file', $originalLogPath).
$log = (& $py -X utf8 $cli --help --json @logArgs | ConvertFrom-Json).log_file
if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding utf8 -Tail 20 } else { 'No log yet' }
```

Acceptance: root human and JSON help must show the actual effective path, and successful and unsuccessful calls, including help and no-argument discovery, must be logged without changing their exits or requiring network access.

- **Installable skill pointer**: agents invoking from any caller cwd resolve `scripts/t-gitlab.py` and Dell Python through `skills/t-gitlab/SKILL.md` (`%USERPROFILE%\.agents\skills\t-gitlab` + `docs/lan-bridge-config.md`).
- **Single Ready vs full prep**: use `t-gitlab set-draft --url <MR_URL> --ready|--draft` for a Draft/Ready toggle after Dell-side history, gate, and description checks pass. The retired `mr_ready_run.py` runner is gone; there is no separate full-prep route.
- **Single CI status/log/retry vs strict gate verdict**: use `t-gitlab overview`, `job-log`, and `job-retry` for CI checks, failed job logs, and targeted retries; use `t-gitlab pipeline-verify --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON>` strictly for a `pipeline-observer-checks/1` SHA + required-check-profile verdict (legacy `docs/pipeline-observer.md` `probe.py` uses the same strict gate through the t-gitlab transport). After a push, use `ci-wait` for the exact new SHA; use `mr-summary` for several MRs at once; use `merge-mr` when the caller explicitly requests a merge; GitLab enforces its own policy.
- **Push a branch through Lenovo**: use the branch-only workflow to return the verified remote SHA and leave MR creation to the caller (`t-gitlab create-mr`/`set-draft`). [Branch-only publication](dell-lan-branch.md)
- **Transfer/publish & GitHub mirroring**: use `docs/dell-lan.md` / `docs/dell-lan-standalone.md` for Dell-to-Lenovo branch transfer or combined publication, and `docs/mirror-mr.md` (`skills/mirror-mr/SKILL.md`) for explicit private GitHub mirroring.

## Core Workflows

1. **Discover, invoke from any cwd, & validate offline (Dell)**:
   - Bootstrap `$cli` (`<checkout>\scripts\t-gitlab.py`) and `$py` once in PowerShell from any caller working directory:
     ```powershell
     $link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-gitlab') -Force -ErrorAction Stop
     $skillDir = if (@($link.Target)[0]) { [string]@($link.Target)[0] } else { $link.FullName }
     . (Join-Path $skillDir 'scripts\resolve.ps1')
     ```
   - Mapping rule: every logical `t-gitlab <subcommand> ...` command string in `workflows` / `next_actions` executes as `& $py -X utf8 $cli <subcommand> ...` (for example `& $py -X utf8 $cli workflows`, equivalent to `& $py -X utf8 "<checkout>\scripts\t-gitlab.py" workflows`), or directly via `& (Join-Path $skillDir 'scripts\resolve.ps1') <subcommand> ...`.
   - `& $py -X utf8 $cli --help` (human guide; pass `--help --json` for derived machine schema + constraints)
   - `& $py -X utf8 $cli workflows` (structured JSON examples + `invocation` mapping)
   - `& $py -X utf8 $cli validate --target-command reply --url <MR_URL> --discussion-id <ID> --body <TEXT>`
   - Pass `--plan` / `--dry-run` on GitLab read/write commands only (`overview`, `diff`, `discussions`, `reply`, `resolve`, `comment-line`, `create-mr`, `set-draft`, `close-mr`, `append-image`, `rebase`, `approve`, `job-log`, `job-retry`, `pipeline-verify`, `mr-summary`, `ci-wait`, `merge-mr`, `auto-merge`; unsupported on local/reconcile commands `read-chunk`, `validate`, `status`, `resume`, `workflows`, `eval`, `search`). `close-mr` runs immediately without a mandatory second confirmation.
2. **Triage discussions & reply (`discussions -> reply -> resolve`)**:
   - `& $py -X utf8 $cli discussions --url <MR_URL> --unresolved` (resolvable threads by default; opt-in `--include-non-resolvable` / `--include-system`; `--discussion-id` / `--note-id` inspect targeted non-resolvable threads; oversized previews link `read-chunk`).
   - `& $py -X utf8 $cli reply --url <MR_URL> --discussion-id <ID> --body-file <PATH> --op-id <OP_ID>` (requires non-empty actor, complete baseline IDs, exact body, and single readback match).
   - `& $py -X utf8 $cli resolve --url <MR_URL> --discussion-id <ID> --resolved` (or `--unresolve`).
3. **Create / update / rebase MR (`create-mr`, `set-draft`, `append-image`, `rebase`, `close-mr`)**:
   - `create-mr` verifies pushed `--expected-sha`, defaults `--target-branch` to project `default_branch`, enforces `squash=true` and `remove_source_branch=true`, and reports exact `differences` if an open MR already exists.
   - `append-image` uploads via `POST /projects/:id/uploads`, durably persists the upload markdown before updating description, appends markdown at the end, and verifies exact marker via readback.
   - `rebase` rebases the MR onto the latest commit of its existing target branch (`PUT /merge_requests/:iid/rebase`), preserves source/target branch names, polls async `rebase_in_progress`, verifies target tip ancestry (`merge_base` or non-timed-out `compare`) and observed source head, and detects conflicts/drift without duplicate submissions.
4. **Strict inline comments, approvals & explicit merge (`diff`, `comment-line`, `approve`, `merge-mr`)**:
   - `diff` pins MR head `sha` + `diff_refs` before and after pagination, checks `/versions` (`overflow`, `without_files`, `timeout`, availability, commit SHA) and `collapsed`/`too_large` files, and attaches compact ready `inline_positions` inside chunks only when comprehensive/pinned.
   - `comment-line` accepts `--position` / `--position-file` alongside `--path`/`--new-line`/`--expected-sha`, verifies current MR/`diff_refs`/hunk line (`old_line` forbidden on `+`, exact on context ` `), refuses ambiguity/removal or stale SHAs, and verifies unambiguous single-candidate readback using pre-write note IDs + actor.
   - `approve` checks active Lenovo account (`GET /user` + current-SHA approval readback (DevPlatform on the corporate host)) AND `--expected-sha`; if the MR moved, returns both `expected_sha` and `observed_sha` plus a ready `diff` action. It submits only via Spirit `POST https://devplatform.tcsbank.ru/api/v2/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}/approvals` with the dynamic confirmed active DevPlatform UUID, never native GitLab `POST .../approve` or any fallback for any host; unsupported hosts are blocked, including for `--plan` and recovery. Identity lookup uses GitLab `/user`, then the pinned DevPlatform MR GET matching `User.attributes.preferredUsername`; a unique UUID from the last segment of `self` or `attributes.id` is required, and missing or conflicting UUID blocks before POST (no other MR fallback, no POST retry). Confirmation requires separate DevPlatform MR GET `lastCommitSha`, `Approval.sha`, `preferredUsername` AND ID, and a fresh GitLab HEAD recheck (HTTP `201` and GitLab `approved_by` do not suffice).
   - Corporate approval recovery is [bound to the original actor, UUID and SHA](t-gitlab-approvals.md); recovery reads only and never retries an unknown POST. Installed route (`t-gitlab.cmd`/`resolve.ps1` through Lenovo bridge), idempotency, and limitations are documented there.
5. **CI investigation and Playwright artifacts**. See [CI workflows and artifacts](t-gitlab-ci-artifacts.md) for CI reads, recovery, and SHA-bound artifact export.
6. **Large outputs, chunk split protocol, & crash reconciliation (`read-chunk`, `status`, `resume`)**:
   - Every chunk stored via `write_chunks` bounds serialized `ensure_ascii=True` output (including `read-chunk` envelope overhead) to `<= 16,384` bytes. Oversized discussion notes split into parts retaining `note.id` + `author` plus `body_part`/`body_total_parts` inside `chunked_part`/`chunked_total_parts` slices so callers reconstruct full threads by joining ordered parts.
   - On exit `3` or `5` (timeout/interruption), **never resubmit** — run `& $py -X utf8 $cli resume --op-id <OP_ID>` to poll an in-flight queue/reconcile job (retaining staged inputs until terminal) or dispatch read-only GitLab readback reconciliation without duplicate writes. (`status --op-id <OP_ID>` returns compact status/identity fields without echoing request bodies.)

## Transfer review

`transfer-review` -> [docs](t-gitlab-transfer-review.md).

## Remediate approved blockers as one intent

`remediate-mr` composes the existing `job-retry` owner on Dell. Each retry uses the signed Lenovo bridge and its own durable operation/job IDs. All GitLab reads and writes remain on Lenovo. The command returns a verified readiness observation or structured `input` containing the remaining blockers, exact SHA and original operation ID. Discussion resolution is refused: GitLab exposes no conditional write that can prove a reviewed thread is unchanged at the PUT, so a selected discussion produces a typed `discussion_resolution_not_atomic` blocker with zero provider calls instead of closing a concurrently modified thread.

Read a pinned decision template first:

```powershell
& $py -X utf8 $cli remediation-overview --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON>
```

The required profile uses `pipeline-observer-checks/1`. `decisions_template` contains unresolved discussion IDs with content digests and latest failed job IDs with pipeline IDs. Discussions are evidence only and must remain unselected; any selected discussion is refused. Read the same-SHA job evidence and keep only jobs whose failure is suitable for a safe retry. Set `safe_to_retry` to true for those entries and save the complete template as UTF-8 JSON. A reply alone is never evidence that a thread is addressed. `candidate_counts.omitted` reports candidates outside the bounded template; rerun the overview after resolving a batch manually.

The decision file has exactly this shape (copy actual identifiers and digests from the overview):

```json
{
  "schema": "t-gitlab-remediation/1",
  "mr_url": "https://gitlab.example/team/app/-/merge_requests/11",
  "expected_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "discussions": [],
  "jobs": [{ "id": 80, "pipeline_id": 8, "safe_to_retry": true }]
}
```

```powershell
& $py -X utf8 $cli remediate-mr --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON> --decisions-file <DECISIONS_JSON> --op-id <OP_ID> --plan
& $py -X utf8 $cli remediate-mr --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON> --decisions-file <DECISIONS_JSON> --op-id <OP_ID>
```

`--plan` and `validate --target-command remediate-mr` are offline. The operation binds canonical URL, exact SHA, profile digest and reviewed decisions. Optional `--decisions-sha256` and `--profile-sha256` also pin the file bytes during validation. An existing operation cannot be rebound to different decisions. `resume` uses its saved decisions, so it does not depend on retaining the decisions file.

Before each mutation, the existing owner rechecks an open MR at the supplied SHA, current required approval rules and at least one current approver. A guarded retry requires an explicit safe-to-retry decision, rejects known manual/deployment jobs, and retains the existing failed/latest-attempt/current-pipeline/SHA checks. The safety assertion comes from the caller's investigation; the API does not prove arbitrary job side effects. Discussion resolution is not attempted: GitLab's discussion endpoint has no conditional write, so `remediate-mr` refuses a non-empty discussion selection before any provider read or write with `reason_code: "discussion_resolution_not_atomic"` and `required_action: "resolve_selected_threads_manually_then_start_new_operation"`. `--plan` lists those selections under `refused_actions`.

An invocation accepts at most 20 actions, performs at most one retry POST per selected job, and makes one final strict readiness check. Pre-action observations are bounded by the action count. A pending pipeline or another remaining blocker returns exit `1` plus `input`; after the blocker changes, `resume --op-id <OP_ID>` checks again without repeating completed writes. A child proven to have stopped before its write can be attempted under a new child ID at most three times. Any uncertain child reuses its original ID and performs readback only; an unacknowledged retry cannot be attributed from a coincidentally newer job ID. Partial success remains in `steps`.

Standalone `resolve --require-approval` also returns `discussion_resolution_not_atomic` before contacting GitLab. An operator can review and resolve the thread manually, then start a new remediation operation.

`verdict: "ready"` means the exact-SHA approval, discussion, required-CI and native mergeability checks passed at `observed_at`. Completed replay returns `cached: true` and preserves that timestamp. Use a fresh `remediation-overview` for a new observation. The intent never creates approvals or merges the MR; an explicitly requested `merge-mr` delegates policy to GitLab and pins the supplied head SHA. Discussion synchronization with GitHub is outside this workflow.

Portable fixtures cover CLI execution, durable crash recovery, signed queue envelopes and worker CLI argument round trips. The queue fixture substitutes the syntax-validator adapter and GitLab service; native PowerShell, Windows locks, SMB and live GitLab acceptance remain host checks.

## Exit Codes & Standalone Evals

| Exit | Meaning                                                              |
| ---- | -------------------------------------------------------------------- |
| `0`  | Success (read complete or write verified via readback)               |
| `1`  | Terminal mismatch / blocker (SHA drift, bad diff line, auth 401/403) |
| `2`  | Invalid offline input, URL, SHA, baseline, or bridge configuration   |
| `3`  | Bridge wait timeout / unknown worker outcome (`resume --op-id`)      |
| `4`  | GitLab conflict (`409` / `422`)                                      |
| `5`  | Mutation outcome uncertain; readback reconciliation required         |
| `6`  | Incomplete pagination or GitLab diff/server limit hit                |

`ci-wait` returns `0` only for `passed`, `1` for `failed`/`head_drift`, and `3` for `absent`, `pending`, or `unknown`. `merge-mr` returns `1` with a `blocked` verdict for head drift or an explicitly requested CI profile failure, and `5` with a typed `merge_mr_rejected` error when GitLab rejects the PUT (including HTTP status), or when the mutation cannot yet be proven; same-op recovery remains read-only.

Run standalone offline agent evals on demand (not part of CI or `test:affected`):

```powershell
& $py -X utf8 $cli eval --metrics-out <path>/eval-metrics.jsonl --baseline <path>/eval-metrics.jsonl
```

See [paired merge](t-git-pair.md#merge-evidence-and-retention) for `--pair-state-sha256` safeguards and recovery.
