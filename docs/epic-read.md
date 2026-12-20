# Signed one-job epic read over the LAN bridge

Agent entry. Use this route when one Dell-side call must read one Jira epic,
its subtasks, and the diffs of related MRs (OpenAPI/DTO) through one signed
Lenovo job. `scripts/epic_read.py` is the transport CLI: it renders the
command, submits exactly one signed job, fetches the MAC-verified bounded
JSON result, and continues an existing job by its original `job_id`.

The Lenovo worker `scripts/epic_batch.py` is supplied separately and is not
edited or replaced by this route. The worker performs the epic read using
the existing `t-jira` and `t-gitlab` tooling and prints one bounded JSON
object with `summary` and `details`.

Do NOT use it for: live queue/host tests, worker implementation, Jira/GitLab
writes, multiple jobs per request, or bypassing the existing queue/key/MAC
protocol.

## Files

- `scripts/epic_read.py` — CLI, command builder, signed submit/fetch, and
  bounded result classifier.
- `tests/epic_read/test_epic_read.py` — offline signed-queue transport tests.
- `docs/epic-read.md` — this route.

## Inputs and exact commands

Placeholders only; never commit real queue, key, or host paths.

Submit one new signed job and wait for its terminal result:

```text
python scripts/epic_read.py --epic <KEY> --config <targets.json> --target <name>
```

Preview the exact rendered command without touching the queue or key:

```text
python scripts/epic_read.py --epic <KEY> --config <targets.json> --plan
```

Continue the SAME job after a bounded wait or any interruption:

```text
python scripts/epic_read.py --job-id <JOBID> --config <targets.json> --target <name>
```

`--epic` may also be passed with `--job-id` so the returned receipt labels
the epic; it does not rebuild or resubmit the command. The resume path never
calls `publish`, never requires a Lenovo checkout path, and cannot create a
second job.

Common overrides (config is optional when these are supplied):

```text
--queue <queue-dir> --key-file <key-path> --key-format raw|base64
--lenovo-checkout <absolute Lenovo repo root> --lenovo-python <python.exe>
--wait <seconds> --poll <seconds> --job-timeout <1..600> --max-output <1..262144>
```

If you used direct `--queue`/`--key-file` overrides instead of a config file,
pass the same overrides again when resuming by `--job-id`.

## Command construction

For a new job the CLI builds the exact Lenovo argv:

```text
[<lenovo_python or "python">, "scripts/epic_batch.py", "--epic", <KEY>]
```

It renders that argv through the canonical short-command gate in the
`powershell` dialect, then seals one job with:

- `working_directory` and `expected_working_directory`: configured/overridden
  absolute Lenovo checkout root (the repo root where `scripts/epic_batch.py`
  lives);
- `timeout_seconds`: `--job-timeout` / target `job_timeout_seconds`;
- `max_output_bytes`: `--max-output` / target `max_output_bytes`;
- `return_files`: empty (the worker returns bounded JSON on stdout).

`--epic` accepts only a safe Jira issue key token (letters, digits, `.`, `_`,
`-`). Invalid keys, missing checkout on submit, missing queue directories,
and bad config fail as exit 2 before any job is published.

## Result schema

Success stdout is one JSON object, schema `epic-read/1`, with:

- `ok`, `exit_code`, `epic`, `target`, `job_id`, `resumed`, `mac_verified`;
- `summary` and `details`: copied from the verified worker JSON object;
- `partial_failure` and `limit_exceeded`: booleans for the two bounded
  failure classes below;
- `classification`: canonical `wait.classify_result` outcome, including the
  refined outcome (`success`, `partial_failure`, `limit_exceeded`,
  `worker_failure`, `unknown_receipt`, `truncated`, `worker_timeout`,
  `unknown_status`);
- `lan_job_status`: canonical `lan-job-status/1` proof for the verified
  result;
- `stdout_bytes`, `max_output_bytes`, optional `worker_meta` (remaining
  worker JSON fields such as schema/addressable references), and
  `next_actions`;
- on failure, `error` with `code`, `message`, `hint`, and structured
  `details`.

The result stays bounded: worker stdout is rejected when it exceeds the
configured `max_output_bytes`, and the transport envelope itself obeys the
existing signed bridge size limits. Addressable detail references produced
by the worker stay in `details`/`worker_meta` instead of expanding the
receipt.

## Partial failure and limit handling

Partial failure (worker exits zero but reports incomplete work):

- Worker JSON marks it with any of `ok: false`, `partial_failure: true`,
  `partial_failures`/`failed_sections` non-empty, `partial`/`incomplete`/
  `degraded` true, `complete: false`, or `status` `partial`/`partial_failure`/
  `incomplete`.
- Receipt: exit 1, `ok: false`, `partial_failure: true`,
  `error.code = "epic_partial_failure"`, `classification.outcome =
  "partial_failure"`. Bounded `summary` and `details` are still preserved
  for inspection.
- `next_actions` offers `read_result` for the same job and `new_job` only
  after addressing the failed section.

Limit exceeded (bounded result or archive was cut off):

- Detected from the transport `output_truncated` flag, worker JSON
  `limit_exceeded`/`limits_exceeded`/`truncated`/`details_truncated`/
  `output_truncated`/`archive_truncated`, `status` `limit_exceeded`/
  `truncated`/`too_large`, error token, or stdout larger than
  `max_output_bytes`.
- Receipt: exit 1, `ok: false`, `limit_exceeded: true`,
  `error.code = "epic_limit_exceeded"`, `classification.outcome =
  "limit_exceeded"` or `"truncated"`. Oversized stdout is not parsed, so
  `summary`/`details` are absent rather than partially trusted.
- Next action: use the worker's bounded summary/addressable details or a
  larger archive with a NEW job id; never treat a truncated result as
  success.

## Timeout and same-`job_id` resume

If `--wait` expires with no verified result:

- Exit 3, `ok: false`, `mac_verified: false`, `resubmit_performed: false`,
  `error.code = "bridge_fetch_timeout"`, original `job_id`, and the verified
  `lan_job_status` (`unknown` or `waiting`, never `running`).
- `next_actions[0]` has `kind: "resume"` and the exact
  `python scripts/epic_read.py --job-id <JOBID> ...` command.
- Continue with that SAME `job_id`. The resume path only calls `fetch_result`
  (read/verify result) and `job_status` (readback on timeout); it never
  publishes, overwrites the signed job, or submits a duplicate. The signed
  job file bytes remain unchanged.

## Exit codes and refusals

| Exit | Meaning |
| --- | --- |
| `0` | Verified success with usable JSON `summary`/`details`. |
| `1` | Verified terminal failure: worker failure/timeout, partial failure, limit exceeded, invalid/non-object worker JSON (`epic_invalid_result`), or unknown worker status. |
| `2` | Invalid CLI/config/queue/checkout or key unusable; nothing was submitted. |
| `3` | No verified result within the wait; `bridge_fetch_timeout` — resume SAME `job_id`. |
| `5` | Tampered or unverifiable signed queue envelope (`bridge_result_unverifiable` / `bridge_job_refused`); `mac_verified: false`, never trust the file and never resubmit. |

A worker failure (`ok: false` without partial data, nonzero exit, or worker
timeout) keeps `mac_verified: true` but is never success. An unparsable or
foreign stdout on a verified success envelope is `unknown_receipt` exit 1,
never success.

## Local verification

```text
python -m unittest discover -s tests/epic_read -p "test_*.py" -v
node scripts/check-file-tokens.mjs
```

The suite uses temporary signed queues, an ephemeral key, and sealed result
fixtures only. It verifies command/plan rendering, exactly one signed job
submission, bounded success parsing, partial failure, limit excess
(transport flag, worker flag, oversized stdout), invalid worker JSON,
tamper refusal, and timeout→same-`job_id` resume with the job count and job
envelope bytes unchanged. No live queue, Lenovo host, Jira/GitLab session,
or worker process is touched.
