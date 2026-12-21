# Operation timings (`operation-timings/1`)

Compact, read-only diagnostics for explaining where a completed or interrupted
agent task spent time across `t-lan`, `t-jira`, `t-git`, and `t-gitlab`.
Collection is passive: it never re-runs an operation, changes an operation
result, or changes scheduling/retry order.

## Storage and privacy

- Journal path: `~/.config/task-runner/timings/events.jsonl`
  (override with `--journal` or `T_OPERATION_TIMINGS_FILE`; disable with
  `T_OPERATION_TIMINGS=0`).
- Bounded retention: at most 5000 events and 1,000,000 bytes. Older events are
  dropped deterministically.
- Allowlisted metadata only: `run_id`, `op_id`, `attempt_id`, `action_type`,
  `stage`, `tool`, `host`, `started_at`, `ended_at`, `duration_ms`, `outcome`,
  `job_id`, `resource_key`, `recovered_from`, `recovered`, `clock_skew_ms`.
- Request/response bodies, URLs, corporate content, credentials and raw
  paths/command strings are never stored. Unsafe resource/target values are
  replaced by a short SHA-256 prefix (`sha:<16 hex>`).
- Python and Node writers share a cross-process lock directory next to the
  journal, so simultaneous CLI events cannot overwrite each other.

## Recording model

Existing CLI invocation logs (`t-lan`, `t-git`, `t-gitlab`, `t-jira`) feed a
`tool_call` timing event automatically. Stage collectors record:

- `t-lan` / `lan_bridge`: same-clock worker marks (`started_at`/`finished_at`
  numeric or ISO-8601) yield `lenovo_exec`; queue/delivery stay `unknown` when
  there is no confirmed same-clock mark.
- `t-jira`: `JiraTransport.request` records `external_request` with a hashed
  path key; managed login records `auth` (`jira:auth:login`) and session reuse
  records `jira:auth:reuse` as `recovered` (not a new authorization); the
  bounded GET/HEAD retry records `retry`.
- `t-git`: invocation log records the result `jobId`/`job_id` when present so
  downstream calls link to the Lenovo job.
- `t-gitlab`: signed bridge publish records `submission`; fetching the result
  records the measured submit-to-result span under `other` (it includes queue,
  execution and delivery) while pure `queue_wait` is recorded as an explicit
  `unknown` interval, never inferred from mixed clocks. `dp auth`, DevPlatform
  HTTP/retry and `dp glab api` intervals record `auth`, `external_request` and
  `retry` metadata. Resumed fetches carry recovery flags.

Use a shared launch id for several Dell → Lenovo calls:
`T_OPERATION_RUN_ID=<launch-id>` (otherwise the operation id is used).
`T_OPERATION_HOST=dell|lenovo` and `T_OPERATION_ATTEMPT_ID` are optional.

## CLI (machine-readable JSON)

The CLI is read-only and non-interactive; it needs no credentials or network.
Use `--help --json` for the structured help metadata (human `--help` renders the
same metadata as text).

```powershell
python scripts/t-timings.py --help --json
python scripts/t-timings.py runs
python scripts/t-timings.py summary --run-id <RUN_ID>
python scripts/t-timings.py summary --op-id <OP_ID>
python scripts/t-timings.py summary --job-id <JOB_ID> --long-wait-ms 30000
python scripts/t-timings.py events --run-id <RUN_ID>
```

`summary` returns:

- `elapsed_ms` — wall-clock span of known intervals;
- `covered_ms` / `uncovered_gap_ms` — union coverage and gaps;
- `calls` — unique non-recovered submissions (resumed/cached/reconciled/
  `resolvedFromUnknown` work on the original job is **not** a new submission);
- `recoveries`, `retries`, `job_ids`, `attempt_ids`;
- `stages.<name>.measured_ms` — union of overlapping/nested intervals per stage
  (`submission`, `queue_wait`, `lenovo_exec`, `auth`, `external_request`,
  `retry`, `result_return`, `tool_call`, `other`), so parallel/nested work is
  never double-counted;
- `unknown_intervals` — missing/invalid start or duration, explicitly listed;
- `clock_skew` — `status` (`detected` | `unknown` | `not_measured_single_host`),
  `measured`, `samples`, and a note. Cross-host wall-clock spans are never used
  to infer queue or delivery when no offset was measured; same-clock
  `duration_ms` values are used instead;
- `measured_reasons` — repeated reads of the same hashed resource key, repeated
  authorization, long queue waits;
- `hypotheses` — separate, explicitly marked `hypothesis: true` candidates
  (caching for repeated reads, sequential external requests worth checking for
  parallel execution) with their basis.

## Example: analyzing an existing slow two-transition Jira run (23 min)

Collection is passive and does not change the Jira CLI command. Attach the same
run id before the existing invocation(s), then analyze the recorded run:

```powershell
$env:T_OPERATION_RUN_ID = "jira-two-transitions"
# Run your existing t-jira command(s), for example on Lenovo:
node scripts/t-jira.mjs ensure --op-id <OP_ID> --issue <ISSUE_KEY> --status <STATUS_ID_OR_NAME>
# Then inspect the run that was recorded:
python scripts/t-timings.py summary --run-id jira-two-transitions
```

Example output (abridged, synthetic values illustrative):

```json
{
  "schema": "operation-timings/1",
  "elapsed_ms": 1380000,
  "calls": 2,
  "recoveries": 1,
  "retries": 1,
  "stages": {
    "queue_wait": {"measured_ms": 420000, "event_count": 2, "unknown_count": 0},
    "lenovo_exec": {"measured_ms": 60000, "event_count": 2, "unknown_count": 0},
    "auth": {"measured_ms": 190000, "event_count": 2, "unknown_count": 0},
    "external_request": {"measured_ms": 310000, "event_count": 7, "unknown_count": 0},
    "result_return": {"measured_ms": 15000, "event_count": 2, "unknown_count": 0}
  },
  "clock_skew": {"status": "unknown", "measured": false, "hosts": ["dell", "lenovo"]},
  "measured_reasons": [
    {"kind": "long_wait", "details": [{"job_id": "...", "duration_ms": 360000}]},
    {"kind": "repeated_authorization", "count": 2},
    {"kind": "repeated_read", "details": [{"resource_key": "sha:...", "count": 3}]}
  ],
  "hypotheses": [
    {"kind": "caching_candidate", "hypothesis": true, "resource_key": "sha:...",
     "basis": "3 measured reads of the same resource key"},
    {"kind": "parallelizable_sequence", "hypothesis": true,
     "basis": "sequential non-overlapping external requests with distinct resource keys"}
  ]
}
```

How to read it:

1. Start with `elapsed_ms` (real wall time) and the stage table; the stages are
   unioned per stage, so nested/parallel calls do not inflate the explanation.
2. Check `clock_skew.status` and `unknown_intervals` before trusting cross-host
   decomposition; unknown intervals are gaps, not zero.
3. `measured_reasons` are facts backed by intervals. `hypotheses` are things to
   investigate (for example, whether the two sequential reads can be parallel
   or cached), not proven causes.
4. A resumed/reconciled operation (`recoveries > 0`) keeps `calls` at the
   original number of submissions; a cached-only recovery with no actual
   submission has `calls: 0`.
