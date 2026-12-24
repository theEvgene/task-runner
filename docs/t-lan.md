# `t-lan` — Agent-First Signed LAN Bridge CLI

`scripts/t-lan.py` (`scripts/t_lan/`) is the agent-first Dell-to-Lenovo LAN execution and recovery CLI built directly over canonical repository foundations: `scripts/lan_bridge/` (HMAC envelopes, `job_status`, `wait_many_windows`, `bridge_syntax`, `classify_result`), `scripts/lenovo_worker/` (`launch.py`, `job_ownership`, `job_reconciliation`), and `scripts/dell_lan/shell_command.py`.

All existing standalone scripts and tests remain unchanged and supported.

## Core Design Guarantees

### 1. Short Verified Jobs & Split Guidance (AC1, AC2)

- **Prepare on Dell -> Send -> Verify**: `t-lan run` validates shell syntax (`bridge_syntax.check`), renders argv via `shell_command.build_for_transport` when `--argv-json` is passed, binds `workingDirectory` / `expectedWorkingDirectory`, seals with the target's 32-byte key (outside queue/share/checkout), publishes to `jobs/<id>.json`, and waits for a MAC-verified result classified via `classify_result`.
- **Packing Guard (Short Jobs Only)**: Commands exceeding `600s` or packing multiple actions (`;`, `&&`, `||`, or multi-line scripts outside quotes) refuse offline with exit `2` (`packed_operation_refused`) and emit concrete `proposed_steps` plus `next_actions` pointing to `t-lan pipeline` or single-step `t-lan run`.
- **Ordered Post-Publication Pipelines (`t-lan pipeline`)**: Executes caller-provided short steps in topological order (`depends_on`), verifies each step via MAC + exit status, and halts downstream progression immediately on failure (exit `1`) or unknown timeout (exit `3`).
- **Strict Ownership Boundaries**:
  - **Publication contents stay caller-owned**: `t-lan` never invents commit messages, release notes, or MR/issue text.
  - **Jira stays with `t-jira`**: Jira operations refuse (`boundary_jira_delegation`, exit `2`) and route to `scripts/t-jira.mjs` (`docs/t-jira.md`).
  - **Git & GitLab stay with `t-git` / `t-gitlab`**: Git mutations and `glab` / MR actions refuse (`boundary_git_delegation` / `boundary_gitlab_delegation`, exit `2`) and route to `scripts/t-gitlab.py` (`docs/t-gitlab.md`).

### 2. Multi-Queue Independence & Host-Bound Authority (AC3)

For live Dell-to-Lenovo operations, select the named target `primary` explicitly. Use `secondary` for fallback and remote worker diagnostics. For dedicated tools taking queue and key paths, use both paths from the same named target. An in-flight job keeps its original route and ID until its outcome is reconciled.

- Multi-target config (`schema: "task-runner/lan-targets/1"`) binds each `--target` to its own `queue_dir`, `key_file`, `worker_config`, `worker_state_dir`, `execution_host` (default `lenovo`), and target-isolated operation log (`<state_dir>/targets/<target>/t-lan-state.json`).
- `t-lan diagnose --all-targets` inspects queues read-only (`isolation_verified`, queue dirs, key custody, retained claims). Isolation conflicts (`shared_queue_dir`, `shared_op_state_file`, `shared_worker_state_dir`) fail with exit `2`.
- Dell never assumes local PID authority over Lenovo workers (`caller_host=dell` != `execution_host=lenovo`). Pass `t-lan diagnose --target <primary> --via <secondary>` to relay strictly read-only Lenovo host PID diagnostics through a healthy secondary target without transmitting keys or credentials.
- Cross-target `--op-id` lookups and worker configs pointing to a different `queueDir` or `keyFile` fail closed (`target_mismatch`, exit `2`).

### 3. Unknown-First Recovery, Host-Bound Settlement & Lock Preservation (AC4)

Corporate GitLab operations can select these same named profiles through
`t-gitlab <command> --target secondary [--config <targets.json>]`. GitLab's
adapter requires a declared name and rejects conflicting route overrides;
it does not change `t-lan`'s existing override behavior. The GitLab operation
journal saves the selected route, so `t-gitlab status/resume --op-id <ID>` can
recover its original queue without repeating target/key flags. GitLab request
state stays in the existing GitLab journal, separate from `t-lan` target state.
See [t-gitlab named targets](t-gitlab.md#select-one-named-signed-bridge-target)
for the exact selection and recovery contract.

- On bridge wait timeout, interrupted `submitting` state with missing queue envelopes (`op_id_unknown_in_flight`, exit `3`), or unknown outcome, **never blindly replay** (`bridge.publish` is never called again). Repeating `--op-id` checks persisted state and live queue envelopes only.
- Live tampered/unverifiable envelopes (`REFUSED`) always override cached `completed` state and exit `5` across `status --job-id`, `status --op-id`, and `run --op-id`.
- `t-lan recover --target <T> --op-id <OP>` (or `--job-id <ID>`):
  1. Checks original job status (`bridge_wait.job_status` / `peek_result`) first.
  2. Adopts verified completed results without resubmitting (`adopted_verified_result`) and refuses tampered envelopes (`exit 5`).
  3. Refuses locally (`host_authority_refused`, exit `2`) on Dell for PID inspection or crash settlement (`--plan` / `--settle-crash`). Pass `--via <secondary>` so Lenovo PID checks (`owner_alive`, `_claimed_tree_alive`) and `job_reconciliation.reconcile` (`lenovo-job-reconciliation/2`) execute on Lenovo, followed by independent Dell MAC verification of `results/<id>.json` and `releases/<id>.json`.
  4. Refuses while keeping locks untouched (`lock_preserved: true`, exit `3`) if unclaimed, missing durable start, owner PID is still alive (`refused_owner_active`), or child process tree is active (`refused_child_tree_active`).

### 4. Out-of-Job-Object Worker Start vs Bound Signed Canary (AC5)

- Direct `worker-start` / `worker-verify` on Dell refuses (`host_authority_refused`, exit `2`). Pass `--via <secondary>` so the healthy secondary invokes a preconfigured target-bound Lenovo host launcher outside the secondary worker's Windows Job Object (`scheduled_task` via `schtasks /Run` or prestarted `local_service` trigger daemon — because `scripts/lenovo_worker/job_tree.py` terminates every Job Object descendant including `DETACHED_PROCESS` before sealing).
- `worker-start` preserves the canonical launch contract: `process_started: true`, `scope: "worker-launch"`, `job_outcome: "not-evaluated"`, `queue_verified: false`.
- `t-lan canary --target <T>` derives its marker deterministically from `(target, op_id)` (when `--op-id` is supplied) so interrupted/repeated canary calls resume cleanly, and verifies both MAC validity and exact stdout marker observation before setting `queue_verified: true`.
- `t-lan worker-verify --target <T> --via <secondary>` performs the relayed out-of-Job-Object launch and then submits the bound signed canary on `<T>`, keeping `process_started` and `queue_verified` distinct.

### Queue Status Metrics (AC2)

`t-lan status` and `t-gitlab status` both read queue metrics through the single sibling calculation `scripts/lan_bridge/queue_metrics.py` (`queue_metrics(queue_root: Path) -> dict`) for the concrete selected queue (`target.queue_dir`, `--queue`, or the configured GitLab queue). Both status JSON payloads expose the result as top-level flattened keys:

- `queue_depth` — integer count of all unfinished published jobs: `pending_count + active_count` plus job-bound claims classified as retained because their claim file mtime age exceeds 600 s (protocol `MAX_EXECUTION_TIMEOUT_SECONDS`). A stale job-bound claim stays in depth because its published job is still unfinished. Jobs with a completed `results/` record are excluded even though their immutable job/claim history remains on disk. Orphan claims without a matching published job (retained evidence outside depth) do not add to depth.
- `pending_count` — integer count of published jobs under `jobs/` with no matching `claims/` record and no completed `results/` record.
- `active_count` — integer count of published jobs under `jobs/` with a matching `claims/` record, no completed `results/` record, and a claim file mtime age at or below 600 s (`MAX_EXECUTION_TIMEOUT_SECONDS`) at `measured_at`. A canonical worker publishes its claim before spawning, so a fresh signed lease is active ownership even when no durable `starts/` record exists yet.
- `retained_count` — integer count of unfinished claims not classified as active (disjoint from `active_count`): job-bound claims with a matching published job and no completed result whose claim file mtime age exceeds 600 s (retained but still counted in `queue_depth`), plus orphan claims without a matching published job (retained and outside `queue_depth`). The 600 s age threshold is a read-only heuristic based only on unverified claim file mtime, not a liveness check or lease expiry/release rule: the calculation never mutates, renews, expires, releases, or recovers a lease, and existing lease/recovery rules still apply unchanged.
- `active_job_age_sec` — non-negative float seconds (rounded to 3 decimals) for the oldest active claim at the single measurement instant `measured_at`, derived from its claim file's mtime because this keyless calculation never opens envelope contents. Retained claims (stale job-bound or orphan) never contribute to age. `null` means there is no active claim or the queue state is unknown; `0.0` is a real age (oldest claim mtime at/after `measured_at`), not an empty-queue sentinel.
- `measured_at` — UTC ISO-8601 timestamp with microsecond precision (`+00:00`) at which the read-only observation completed; all ages are relative to this instant. In the unknown-state object it is still the observation timestamp when the clock is readable, and the empty string `""` only if the timestamp itself could not be obtained.

Unknown values are JSON `null`, never `0`. A queue whose root is absent or not a directory, whose required `jobs/` or `results/` directory is missing/not a directory, whose optional `claims/` exists but is not a directory, or that is unreadable/inconsistent or fails during the calculation yields `null` for every metric except `measured_at` — `queue_depth`, `active_job_age_sec`, `pending_count`, `active_count`, and `retained_count` are all `null` rather than partial counts. A missing optional `claims/` directory is an empty claim set only when the required directories are readable. Only a successfully observed empty queue reports `0` counts, `queue_depth: 0`, and `active_job_age_sec: null`.

The metadata scan is bounded: at most `MAX_SCAN_ENTRIES = 4096` directory entries are visited in total across `jobs/` and `claims/`, and every entry counts toward that budget — valid job/claim records, temporary files, and unrelated names alike (non-canonical or non-`.json` entries are counted, then skipped for parsing). Exceeding the 4096-entry cap returns the unknown-state object (`null` metrics) instead of scanning unbounded history. The scan reads no envelope contents, never enumerates `results/` history (it probes `results/<id>.json` existence at most once per unique discovered id), and does not walk history to answer status. Reading metrics is read-only: it never changes keys, locks, claims, starts, releases, or results, never runs recovery, and its failure never alters the normal status exit code or operation readback. Each primary or secondary queue is measured independently through its own root, so one queue's state or failure never changes the other's metrics. `t-gitlab status` resolves its queue from the saved named route, `--queue`, or legacy config; without any concrete queue it reports `null` metrics.

## Discovery, Invocation & Secret-Safe Call Logging

For Dell skill discovery, installed CLI resolution, and the separate pinned installer step, see [t-lan skill](../skills/t-lan/SKILL.md). The two-host rollout does not install Dell skills in `t-jira` mode.

Root help and subcommand help derive from a single metadata source (`scripts/t_lan/spec.py`, `13` commands `<= 20`) and have **zero side effects** — `--help` and no-arg help perform no queue writes, no state updates, and no log-file creation/appends:

```powershell
$py = & uv python find
& $py -X utf8 scripts/t-lan.py --help
& $py -X utf8 scripts/t-lan.py --help --json
& $py -X utf8 scripts/t-lan.py workflows
& $py -X utf8 scripts/t-lan.py validate --target-command run --target primary --command "Write-Output 'ok'" --config targets.json
```

Effective JSONL invocation log path precedence is `--log-file` -> `T_LAN_LOG_FILE` -> `~/.config/task-runner/logs/t-lan.jsonl`. Root `--help --json` reports `log_file`, and root `--help` prints the resolved path plus a direct PowerShell tail command:

```powershell
$log = (& $py -X utf8 scripts/t-lan.py --help --json | ConvertFrom-Json).log_file
if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Encoding utf8 -Tail 20 } else { 'No log yet' }
```

Every command execution (including CLI parse/validation failures, refusals, and successes) appends one compact `t-lan/log/1` JSONL record containing `op_id`, `command`, `target`, `job_id`, `status`, `exit_code`, `duration_ms`, `error_code`, `error_reason`, and redacted `args` (including `args.argv`) with secrets/tokens/UNC credentials scrubbed.

## Exit Codes

| Exit | Meaning                                                                                                                                        |
| ---- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `0`  | Success (verified job, clean plan/validation, recovered result/crash settlement, or healthy diagnostic)                                        |
| `1`  | Verified worker failure (`status == error` or `exit_code != 0`) or pipeline halted on dependency failure                                       |
| `2`  | Invalid CLI args, packed operation refused, Jira/Git boundary violation, target/host-authority mismatch, isolation conflict, or missing config |
| `3`  | Bridge wait timeout, unknown state (`op_id_unknown_in_flight`), or active lock preventing recovery (**never blindly replay**)                  |
| `4`  | State/file lock contention or conflict (`locked`)                                                                                              |
| `5`  | Tampered/unverifiable queue envelope or failed MAC verification (`refused`)                                                                    |

## Standalone Offline Fixture Evals

Run on-demand offline fixture evaluations (never executes automatically in CI or pre-commit; uses disposable temporary directories and keys outside checkouts):

```powershell
& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\t-lan-eval.jsonl
```

Recorded metrics include `scenarios_total`, `scenarios_passed`, `pass_rate`, `cli_calls_total`, `cli_calls_ok`, `cli_calls_error`, `expected_calls_total`, `extra_actions_total`, `error_recovery_scenarios`, `error_recovery_passed`, and `baseline_comparison`.

## Best-Practice Alignment (PDF Compliance & Non-Applicability)

- **Applied practices**: single `spec.py` metadata source for CLI & help; non-mutating, zero-log human/JSON help at all levels with root embedded workflow instructions and effective `log_file`; compact versioned JSON (`t-lan/1`) and structured errors with `next_actions`; secret-safe JSONL local logging with redacted `argv` and `error_reason`; minimal `AGENTS.md` index + dedicated `docs/t-lan.md`; `--plan` / `--dry-run` preview on mutating/wait operations plus offline `validate`; locked atomic `--op-id` state; on-demand fixture `eval` with baseline regression check.
- **Justified non-applicability**:
  - **Practice #1 (MCP over CLI / Context bloat)**: `t-lan` exposes local signed-queue file operations and existing Dell/Lenovo Python runners where agents already have shell access; an MCP daemon adds no transport security value over the existing HMAC-signed bridge and `--help --json` schema discovery keeps schema overhead zero until requested.
  - **Practice #5 (Semantic tool discovery / RAG)**: Not applicable because total commands equal `13` (`<= 20` ceiling enforced by `MAX_COMMANDS_THRESHOLD` in `scripts/t_lan/spec.py`).

## Temporary Routing Exceptions (`scripts/routing_guard.py`)

The routing guard for `gitlab` and `jira` is **protected by default** (`default_state: protected`) and has no agent isolation. Temporary exceptions apply only to an exact shared command until explicit `enable` or expiry:

- **CLI**:
  - `routing disable --service gitlab|jira --command "<TEXT>" --user-authorized [--minutes 10]` (`--minutes` default `10`, range `1..1440`; `--user-authorized` confirms a direct user request)
  - `routing enable --service gitlab|jira --command "<TEXT>"`
  - `routing status --service gitlab|jira --command "<TEXT>"`
  - `--help --json` returns the indexed schema (`routing-guard-cli/1`).
- **Python interface**: `scripts/routing_guard.py` exposes `main(argv) -> int` (`argv` excludes `routing`) and `is_disabled(service, raw_command) -> bool`, with `T_ROUTING_STATE_DIR` for isolated test fixtures and secret-free audit logging.
