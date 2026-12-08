# `t-gitlab` — Agent-First GitLab CLI over Signed LAN Bridge

`scripts/t-gitlab.py` provides an intent-oriented GitLab CLI designed for coding agents running on Dell while all corporate GitLab authentication (`dp glab api`) stays isolated on Lenovo behind the existing HMAC-signed LAN bridge (`scripts/lan_bridge/lan_bridge.py`).

## Security & Host Boundaries

### Add one local commit to an open MR

From the project checkout on Dell, run `t-gitlab apply-commit --url <MR_URL> --commit <LOCAL_COMMIT>`. The offline `--plan` resolves the local commit. Execution proves the source project, branch and current head through Lenovo. Dell obtains a missing source head through signed first-import, prepares the selected change in an isolated clone, and records the prepared SHA before branch publication. The Lenovo branch driver verifies its parent, pushes with an exact lease, then reads the remote ref. Dell confirms the MR head with a fresh signed read. The installed branch transport needs the configured Lenovo share path to be accessible from Dell.

From the Dell project in cmd.exe, run the installed launcher.

```cmd
"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd" apply-commit --url <URL> --commit <commit>
```

Repeat the command with the original `--op-id` after an interrupted call. A completed operation returns its saved receipt. A pending branch publication reuses the original job. A conflict or an already-applied change stops before push.

### Read approval and merge evidence

`overview` returns `approval_evidence.approvers`, `required_rules`, and `mergeability.mergeable` on the observed SHA. A blocked verdict carries GitLab's `block_reason`. Each unavailable field is null with a reason in its evidence object. The discussion summary has its own completeness. On head drift, discard the collected evidence and read a new overview.

- **Auth on Lenovo only**: all GitLab REST calls execute via `dp glab api --hostname <host> --method <METHOD> <relative_path>` with `DP_NO_WARNINGS="true"` and a single proxy-strip retry on `127.0.0.1:9` refusal. Never place tokens or URLs with embedded credentials in Dell CLI inputs or the queue.
- **Fail-closed `--mode auto` on Dell**: default `--mode auto` always targets the signed LAN bridge and refuses live operations on Dell when LAN configuration is missing (`bridge_config_missing`, exit `2` actionable JSON) — never falling back to local `dp glab` even if `T_GITLAB_LOCAL=1` is set. Lenovo worker executions explicitly pass `--mode lenovo-local`; offline `--help`, `--help --json`, `workflows`, `validate`, `eval`, `--plan`/`--dry-run`, `status`, local `read-chunk`, and completed `resume` readback run without bridge config.
- **Transport**: Dell builds one Lenovo argv rendered strictly with `scripts/dell_lan/shell_command.py` (`--dialect powershell`). Multiline/quote-heavy free text (`--body`, `--title`, `--description`) and uploaded images (`--image-file`) are staged onto the owner-provided SMB shared folder (`--shared-dell-dir` -> `--shared-lenovo-dir`), never interpolated inline.
- **No live writes from worker tests**: automated tests and `t-gitlab eval` use offline HTTP/CLI doubles and disposable local queues only. Manager owns live corporate GitLab acceptance on Lenovo against test branches/MRs.

## Select one named signed bridge target

Use `--target secondary` to select a complete profile from the existing
`t-lan` configuration. Named selection uses explicit `--config`, then
`T_LAN_CONFIG`, then `~/.config/task-runner/lan-targets.json` when present,
otherwise `lan-bridge.json`. The name must be declared in `targets`, or match
an explicitly named flat profile. An unnamed legacy config cannot acquire an
arbitrary target name.

Example configuration, with different queues and keys:

```json
{
  "schema": "task-runner/lan-targets/1",
  "default_target": "primary",
  "targets": {
    "primary": {
      "queue_dir": "//lenovo/bridge-primary",
      "key_file": "C:/private/primary.key",
      "key_format": "raw",
      "lenovo_python": "C:/Python/python.exe",
      "lenovo_checkout": "C:/tools/task-runner",
      "shared_dell_dir": "//lenovo/share-primary",
      "shared_lenovo_dir": "C:/bridge/share-primary"
    },
    "secondary": {
      "queue_dir": "//lenovo/bridge-secondary",
      "key_file": "C:/private/secondary.key",
      "key_format": "base64",
      "lenovo_python": "C:/Python-secondary/python.exe",
      "lenovo_checkout": "C:/tools/task-runner-secondary",
      "shared_dell_dir": "//lenovo/share-secondary",
      "shared_lenovo_dir": "C:/bridge/share-secondary",
      "wait_seconds": 30,
      "poll_seconds": 1,
      "job_timeout_seconds": 120,
      "max_output_bytes": 65536
    }
  }
}
```

The canonical `t-lan` resolver owns profile aliases and defaults, including
`expected_cwd` as the effective Lenovo checkout/working directory. `t-gitlab`
selects queue, key path/format, Lenovo Python/checkout and shared mappings from
that single profile. Legacy `T_GITLAB_*` settings do not supplement it. An
explicit queue/key/format/Lenovo/shared override must match the selected route;
it cannot replace one field. Route paths must be absolute and contain no `..`
components, whose meaning can change across directory links. `--wait` and `--poll` may adjust bounded observation
without changing route identity. Key paths and key bytes are never included in
named-route output or conflict details.

After the standard `$py`/`$cli` bootstrap:

```powershell
& $py -X utf8 $cli overview --url <MR_URL> --target secondary --config C:/private/targets.json --plan
& $py -X utf8 $cli overview --url <MR_URL> --target secondary --config C:/private/targets.json --op-id secondary-overview-001
& $py -X utf8 $cli status --op-id secondary-overview-001
& $py -X utf8 $cli resume --op-id secondary-overview-001
```

Plan/validate resolve the profile and check explicit conflicts without loading
the signing key or publishing a job. Unknown targets and conflicting settings
return a typed error before signing, staging or queue publication. Named
selection applies to Dell `auto`/`bridge` mode; it is not passed to the Lenovo
worker's `lenovo-local` invocation.

On execution the existing GitLab journal records a private snapshot of the
resolved route before dispatch. Public results include `target`, `op_id` and
`job_id` when known. The journal keeps the GitLab request target separately;
the profile's `t-lan` state directory does not relocate the GitLab journal.
If the original call used `--state-dir`, retain it for status/resume.

After timeout, use the original operation ID. Status/resume restore its saved
queue and settings even if current defaults, environment or the source config
have changed or disappeared. They do not send the original command again.
An explicitly different target/queue/key/format/cwd/Lenovo route is rejected,
including for completed operations, and leaves the saved operation unchanged.
An explicit `--config` on recovery is checked against the saved route; omit it
to recover from the snapshot. A legacy operation without a saved named route
cannot be reassigned to a new target.

The same selection governs `apply-commit` source/import/publication and the
share used by `read-chunk`. Both continue to use their existing owners and
signed transport. Calls without `--target` or a saved named route retain the
previous manual configuration contract.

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
   - Pass `--plan` / `--dry-run` on GitLab read/write commands only (`overview`, `diff`, `discussions`, `reply`, `resolve`, `comment-line`, `create-mr`, `set-draft`, `close-mr`, `append-image`, `rebase`, `approve`, `job-log`, `job-retry`, `pipeline-verify`, `mr-summary`, `ci-wait`, `merge-mr`; unsupported on local/reconcile commands `read-chunk`, `validate`, `status`, `resume`, `workflows`, `eval`). `close-mr` runs immediately without a mandatory second confirmation.
2. **Triage discussions & reply (`discussions -> reply -> resolve`)**:
   - `& $py -X utf8 $cli discussions --url <MR_URL> --unresolved` (full paginated threads, humans + bots included, system events opt-in via `--include-system`; oversized previews enforce a byte budget and link `read-chunk`).
   - `& $py -X utf8 $cli reply --url <MR_URL> --discussion-id <ID> --body-file <PATH> --op-id <OP_ID>` (requires non-empty actor, complete baseline IDs, exact body, and single readback match).
   - `& $py -X utf8 $cli resolve --url <MR_URL> --discussion-id <ID> --resolved` (or `--unresolve`).
3. **Create / update / rebase MR (`create-mr`, `set-draft`, `append-image`, `rebase`, `close-mr`)**:
   - `create-mr` verifies pushed `--expected-sha`, defaults `--target-branch` to project `default_branch`, enforces `squash=true` and `remove_source_branch=true`, and reports exact `differences` if an open MR already exists.
   - `append-image` uploads via `POST /projects/:id/uploads`, durably persists the upload markdown before updating description, appends markdown at the end, and verifies exact marker via readback.
   - `rebase` rebases the MR onto the latest commit of its existing target branch (`PUT /merge_requests/:iid/rebase`), preserves source/target branch names, polls async `rebase_in_progress`, verifies target tip ancestry (`merge_base` or non-timed-out `compare`) and observed source head, and detects conflicts/drift without duplicate submissions.
4. **Strict inline comments, approvals & explicit merge (`diff`, `comment-line`, `approve`, `merge-mr`)**:
   - `diff` pins MR head `sha` + `diff_refs` before and after pagination, checks `/versions` (`overflow`, `without_files`, `timeout`, availability, commit SHA) and `collapsed`/`too_large` files, and attaches compact ready `inline_positions` inside chunks only when comprehensive/pinned.
   - `comment-line` accepts `--position` / `--position-file` alongside `--path`/`--new-line`/`--expected-sha`, verifies current MR/`diff_refs`/hunk line (`old_line` forbidden on `+`, exact on context ` `), refuses ambiguity/removal or stale SHAs, and verifies unambiguous single-candidate readback using pre-write note IDs + actor.
   - `approve` checks active Lenovo account (`GET /user` + `/approvals`) AND `--expected-sha`; if the MR moved, returns both `expected_sha` and `observed_sha` plus a ready `diff` action.
5. **CI investigation & retry (`overview`, `job-log`, `job-retry`)**:
   - `overview` returns current-SHA pinned pipeline status, compact `discussions` unresolved resolvable count across all pages, bounded regular failed job summaries/IDs (with `failed_jobs_chunks` + `read-chunk` when many fail), and separate `failed_triggers` without emitting unsupported `job-log`/`job-retry` actions for trigger bridges or unpinned jobs.
   - `job-log --url <MR_URL>` ALWAYS pins the job commit against the current MR head SHA (plus `--expected-sha` if also supplied), strips ANSI escapes, redacts secrets, caps `tail_preview` bytes, and writes chunks; `--host <H> --project <P>` without `--url` runs historical/project-only mode (`sha_verified: false` unless `--expected-sha` is passed).
   - `job-retry` proves pre-POST that the job is `failed`, not retried, latest attempt for its name, and (when `--url` passed) belongs to the exact requested MR's current pipeline and SHA; it persists the baseline before POST and verifies the returned `new_job_id`. Without that identity, recovery remains unknown.
6. **Multi-MR summary, post-push CI wait, and explicit merge (`mr-summary`, `ci-wait`, `merge-mr`)**:
   - `mr-summary --url <MR_URL> --url <MR_URL> [--max-mrs N] [--profile-file <PROFILE_JSON>]` is read-only and returns one `results[]` entry per caller-supplied MR. Each entry carries the observed head SHA, latest SHA-pinned pipeline, approvals, merge blockers, required approval/CI checks, failed jobs, and completeness. An unavailable or incomplete MR is isolated in its own entry and never erases the other results. `--profile-file` adds the strict `pipeline-observer-checks/1` verdict at each observed head.
   - `ci-wait --url <MR_URL> --expected-sha <PUSHED_SHA> [--max-polls N] [--interval-seconds S]` polls only the pipeline for that exact SHA. It distinguishes `absent`, `pending`, `failed`, `passed`, `unknown`, and `head_drift`; a terminal verdict or drift stops polling. Failure output includes SHA-verified failed job IDs plus ready `job-log` and `job-log --attempt-summary` evidence commands. `--max-polls` is 1-60 and `--interval-seconds` is 0-60.
   - `merge-mr --url <MR_URL> --expected-sha <SHA> [--squash|--no-squash] [--remove-source-branch|--keep-source-branch] [--profile-file <PROFILE_JSON>]` checks head identity and sends one native PUT `/projects/:id/merge_requests/:iid/merge` with `sha`, `squash`, and `should_remove_source_branch`. GitLab enforces policy; approval, discussion and CI reads are not prerequisites. `--profile-file` opts into a caller-requested CI gate. Head drift or explicit profile failure blocks before PUT. Validate and the signed worker preserve controls. The durable attempt marker precedes PUT; unknown results use same-op read-only replay/`resume`. Verification requires the matching head and acknowledged result SHA; otherwise attribution remains unknown. No approvals, resolves, retries or policy bypass.
7. **Large outputs, chunk split protocol, & crash reconciliation (`read-chunk`, `status`, `resume`)**:
   - Every chunk stored via `write_chunks` bounds serialized `ensure_ascii=True` output (including `read-chunk` envelope overhead) to `<= 16,384` bytes. Oversized discussion notes split into parts retaining `note.id` + `author` plus `body_part`/`body_total_parts` inside `chunked_part`/`chunked_total_parts` slices so callers reconstruct full threads by joining ordered parts.
   - On exit `3` or `5` (timeout/interruption), **never resubmit** — run `& $py -X utf8 $cli resume --op-id <OP_ID>` to poll an in-flight queue/reconcile job (retaining staged inputs until terminal) or dispatch read-only GitLab readback reconciliation without duplicate writes. (`status --op-id <OP_ID>` returns compact status/identity fields without echoing request bodies.)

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

### Dell-owned CI wait

`ci-wait --url <MR> --expected-sha <SHA> --max-polls 10 --interval-seconds 15 --op-id <ID>`
uses one signed read per observation on Dell; intervals are spent on Dell, not
inside a Lenovo worker. The original operation persists the poll budget, the
pending observation ID, the signed job IDs, and `last_ci_observation` (including
observed time, SHA and pipeline). `transport.status` is separate from the CI
outcome. On an uncertain transport result, use `resume --op-id <ID>` to fetch
the original child job before another read. A terminal result or exhausted
budget is replayed rather than silently starting a new wait. Direct Lenovo
polling and required-check-profile behavior are unchanged. A legacy already
submitted wait is recovered through its original signed job.

### Verified Playwright artifacts

`t-gitlab job-artifacts --url <MR> --expected-sha <SHA> --job-id <ID>`
is read-only against GitLab. Dell requires the configured shared LAN directory.
Lenovo downloads the ZIP in binary mode using the existing authenticated client,
proves current MR SHA and parent/child pipeline membership before export and
rechecks after export. CRC, duplicate names, unsafe paths and archive size limits
(64 MiB compressed, 256 MiB expanded, 32 MiB/member, 10,000 entries) fail closed.
Only explicit screenshot mismatch evidence from a Playwright JSON report or
detail trace is paired. Timeout, functional failures and ambiguous attachment
paths do not become baseline candidates. The manifest includes per-attempt test
identity, original PNG dimensions, byte sizes and SHA-256, retry actual equality,
and baseline mapping. A baseline is verified only for an explicitly reported
repository-relative snapshot path with matching content hash at the pinned SHA;
otherwise `baseline_mapping: unresolved`. No guessing custom snapshot templates.
The output is a fresh directory outside checkout in the existing chunk root
(shared on Dell/Lenovo). The signed receipt binds the manifest's hash; Dell checks
the manifest and every PNG before returning its locally usable manifest path.
The manifest is JSON, with `pairs[].images.{actual,expected,diff}.file` relative to
the manifest directory. The operation never changes baselines or Git refs.

Example (abbreviated synthetic manifest):
```json
{"schema":"t-gitlab-job-artifacts/1","parent_pipeline_id":12,"child_pipeline_id":13,"pipeline_id":13,"job_id":24,"pairs":[{"test_id":"spec-id:chromium","attempt":0,"baseline_path":null,"baseline_mapping":"unresolved","retry_actuals":"different","images":{"actual":{"file":"0001-actual.png"}}}]}
```
Refusals include `artifact_head_changed`, `job_provenance_unverified`,
`artifact_duplicate_entry`, `artifact_archive_invalid`, `artifact_path_unsafe`,
`artifact_limit_exceeded` and `artifact_transfer_unverified`.
