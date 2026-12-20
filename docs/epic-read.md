# Signed one-job epic read over the LAN bridge

Use this route when one Dell-side call must read one Jira epic, its subtasks,
and the OpenAPI/DTO diffs of linked MRs through one signed Lenovo job. The
existing `t-jira` and `t-gitlab` read CLIs do the reads on Lenovo;
`scripts/epic_read.py` renders the command, submits exactly one signed job,
fetches the MAC-verified bounded JSON result, and continues an existing job
only by its original `job_id`.

This is read-only. Do not use it for live queue/host tests, Jira/GitLab
writes, multiple jobs per request, or bypassing the queue/key/MAC protocol.

## Files

- `scripts/epic_read.py` — Dell-side transport CLI, command builder, signed
  submit/fetch, and bounded result classifier.
- `scripts/epic_batch.py` and `scripts/epic_batch_lib/` — Lenovo-side worker
  CLI that reads the epic through local `t-jira`/`t-gitlab` adapters and fits
  the output to a byte budget.
- `tests/epic_read/test_epic_read.py` — offline signed-queue transport tests.
- `tests/epic_batch/test_epic_batch.py` — offline worker fixture tests.
- `docs/epic-read.md` — this route.

## Operator commands

Use placeholders only; never commit real queue, key, or host paths. Pass an
epic key in `LEL-<digits>` form.

Preview the exact rendered command without touching the queue or key:

```text
python scripts/epic_read.py --epic <LEL-N> --config <targets.json> --plan
```

Submit one new signed job and wait for its terminal result:

```text
python scripts/epic_read.py --epic <LEL-N> --config <targets.json> --target <name>
```

Fetch/continue the SAME job after a bounded wait or any interruption:

```text
python scripts/epic_read.py --job-id <JOBID> --config <targets.json> --target <name>
```

`--job-id` may also be paired with `--epic` to label the returned receipt; it
does not rebuild or resubmit the command. Resume never calls `publish`, never
requires a Lenovo checkout path, and cannot create a second job.

Common overrides (config may be omitted when queue/key overrides are supplied):

```text
--queue <queue-dir> --key-file <key-path> --key-format raw|base64
--lenovo-checkout <absolute Lenovo repo root> --lenovo-python <python.exe>
--wait <seconds> --poll <seconds> --job-timeout <1..600> --max-output <1..262144>
```

If you used direct `--queue`/`--key-file` overrides instead of a config file,
pass the same overrides again when resuming by `--job-id`.

`--max-output` is the signed transport stdout/stderr capture limit (default
65536). On `--plan`/submit it also bounds the worker JSON: a value lower than
the worker default 60000 is forwarded as `--max-bytes N`. Because the worker
minimum `--max-bytes` is 1024, `--plan` and submit refuse `--max-output` below
1024 as exit 2 before anything is published. Resume by `--job-id` does not
rebuild or resubmit the command, so it accepts the full 1..262144 transport
range, including values below 1024, for verifying the existing result.

## Submitted command and limits

For a new job `epic_read.py` builds this Lenovo argv:

```text
[<lenovo_python or "python">, "scripts/epic_batch.py", "--epic", <KEY>]
```

When the effective `--max-output` (CLI override or target
`max_output_bytes`) is lower than 60000 and at least 1024, the argv also
carries `["--max-bytes", <N>]` with `N` equal to that `--max-output`. At 60000
or higher the flag is omitted and the worker default 60000 applies, so the
60000 worker cap still fits inside the transport budget. Defaults are 60000
worker bytes and 65536 transport bytes. A `--max-output` below 1024 is
refused on `--plan`/submit with exit 2; on resume it is allowed because resume
never rebuilds the worker command and only verifies the existing job output.

It renders the argv through the canonical short-command gate in the
`powershell` dialect and seals one job with:

- `working_directory` and `expected_working_directory`: configured/overridden
  absolute Lenovo checkout root (the repo root containing `scripts/epic_batch.py`);
- `timeout_seconds`: `--job-timeout` or target `job_timeout_seconds` (1..600);
- `max_output_bytes`: `--max-output` or target `max_output_bytes` (default
  65536, range 1..262144), the signed job's stdout/stderr capture limit;
- `return_files`: empty (the worker returns bounded JSON on stdout).

Invalid CLI/config/queue/key/checkout options fail as exit 2 before any job is
published. The transport only checks a safe key token; the worker enforces
`LEL-<digits>` and returns its own `invalid_arguments` JSON for other keys.

`epic_read.py` forwards only the `--max-bytes` value derived from a
`--max-output` lower than 60000; other worker tuning flags are not forwarded
and use worker defaults. The worker CLI itself is:

```text
python scripts/epic_batch.py --epic <LEL-N> [--max-bytes N] [--max-subtasks N]
  [--max-mrs N] [--max-diff-chunks N] [--max-files N]
  [--max-jira-result-bytes N] [--timeout SECONDS] [--chunk-dir <dir>]
```

| Worker option             | Bounds / default              | Effect                                                |
| ------------------------- | ----------------------------- | ----------------------------------------------------- |
| `--max-bytes`             | 1024..262144, default 60000   | Hard cap on the final one-line JSON including newline |
| `--max-subtasks`          | 1..500, default 50            | Maximum subtasks read                                 |
| `--max-mrs`               | 1..100, default 20            | Maximum linked MRs read                               |
| `--max-diff-chunks`       | 1..500, default 20            | Maximum MR diff chunks read                           |
| `--max-files`             | 1..500, default 50            | Maximum OpenAPI/DTO file entries kept                 |
| `--max-jira-result-bytes` | 4096..2000000, default 128000 | Cap when hydrating stored Jira extracts               |
| `--timeout`               | >0..600, default 60           | Per local `t-jira`/`t-gitlab` adapter call timeout    |
| `--chunk-dir`             | optional                      | Forwarded to `t-gitlab` chunk operations              |

## Worker result and exit codes

`epic_batch.py` emits one secret-redacted JSON line, schema `epic-batch/1`,
within `--max-bytes`:

- `summary`: epic identity/status, subtask/MR/file counts, `complete`,
  `truncated`, `partial_failures`, `max_bytes`, and active `limits`;
- `details`: `epic`, `subtasks`, `mrs`, and relevant OpenAPI/DTO `files`
  (path, classification, address, and bounded excerpt);
- `failures` and `truncations`: structured stage/target/code records;
- `recovery` (`same_job_id_only: true`, `resubmit: false`, and any original
  recovery `job_id`) and `next_actions` (including addressable `t-jira
read-chunk` / `t-gitlab read-chunk` commands);
- addressable details such as Jira `extract_address` and MR `diff_address`
  (`handle`, `read_chunks`, `total_chunks`) stay in `details` instead of
  expanding the receipt.

| Worker exit | Meaning                                                                                                      |
| ----------- | ------------------------------------------------------------------------------------------------------------ |
| `0`         | Success: `ok: true`, no failures or truncations.                                                             |
| `1`         | Blocked: primary epic unavailable (non-timeout) or internal failure.                                         |
| `2`         | Invalid arguments; no adapter calls were made.                                                               |
| `3`         | Unknown: at least one nested adapter failure was `bridge_fetch_timeout`; no automatic retry or resubmission. |
| `6`         | Incomplete: partial failure or limit/truncation, with primary data still present.                            |

Nonzero incomplete results still carry bounded data. On exit 6 `ok` is
`false`, `summary.complete` is `false`, and successful sections stay in
`details`/`failures`/`truncations` as far as `--max-bytes` allows. When the
byte budget is tight, fitting progressively strips excerpts, then reduces
details to addresses/minimal summaries, records `byte_budget_exceeded`, and
never exceeds `--max-bytes`; inspect `summary.truncated`, `truncations`, and
`next_actions` before using the result. Limit reasons include
`max_subtasks_exceeded`, `max_mrs_exceeded`, `max_diff_chunks_exceeded`,
`max_files_exceeded`, `jira_result_limit_exceeded`, and
`byte_budget_exceeded`. A limited or partial result is not success.

A nested `bridge_fetch_timeout` failure keeps successful sections and records
`recovery.same_job_id_only: true`, `recovery.resubmit: false`, and the
original `job_id` when the adapter supplied it. Continue that recorded
original job through its owning `t-jira`/`t-gitlab` path; do not submit a new
job.

## Transport receipt and exit codes

On a verified result `epic_read.py` prints one JSON object, schema
`epic-read/1`, with `ok`, `exit_code`, `epic`, `target`, `job_id`,
`resumed`, `mac_verified`, `summary`, `details`, `partial_failure`,
`limit_exceeded`, `stdout_bytes`, `max_output_bytes`, `classification`
(`success`, `partial_failure`, `limit_exceeded`, `worker_failure`,
`worker_timeout`, `unknown_receipt`, `truncated`, or `unknown_status`),
`lan_job_status`, `next_actions`, and optional `worker_meta`. `worker_meta`
holds the remaining worker fields (`schema`, `failures`, `truncations`,
`recovery`, worker `next_actions`, etc.). On failure `error` carries `code`,
`message`, `hint`, and structured `details`.

Verified worker JSON whose `summary`/`details` fit within `max_output_bytes`
is preserved even when the result is partial, limited, or otherwise
non-success: inspect `summary`, `details`, `worker_meta.failures`,
`worker_meta.truncations`, and `worker_meta.recovery` instead of assuming
empty output. The transport flags `partial_failure` when worker JSON reports
`ok: false` with preserved data, and `limit_exceeded` for transport
`output_truncated`, explicit worker limit flags, or stdout over
`max_output_bytes`. Oversized stdout is never parsed: `summary` and `details`
are `null`, exit is `1`, and `error.code` is `epic_limit_exceeded`. Invalid or
non-object worker stdout is `unknown_receipt` / `epic_invalid_result`, never
success. Use `worker_meta.truncations` (not only the transport boolean) to
distinguish worker byte/section limits from partial reads.

| Transport exit | Meaning                                                                                                                                                                                                                        |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `0`            | Verified success with usable worker JSON.                                                                                                                                                                                      |
| `1`            | Verified terminal non-success: worker failure/timeout/partial/limit, invalid/non-object worker JSON (`epic_invalid_result`), or unparsable receipt.                                                                            |
| `2`            | Invalid CLI/config/queue/checkout or unusable key; nothing was submitted.                                                                                                                                                      |
| `3`            | No verified result within `--wait` (`bridge_fetch_timeout`; resume SAME `job_id`), or verified envelope classified `unknown_status` (`worker_status_unknown` on e.g. a non-success worker envelope; inspect preserved output). |
| `5`            | Tampered or unverifiable signed envelope (`bridge_result_unverifiable` / `bridge_job_refused`); `mac_verified: false`; never trust the file or resubmit.                                                                       |

The worker's nonzero exit is not the transport exit. For the common worker
partial/limit output (`ok: false` with `summary`/`details`), preserve and
inspect those fields plus `worker_meta.truncations`/`failures`; the transport
reports the verified non-success with its own exit/classification. To relieve
a worker `--max-bytes`/section limit, use preserved addresses/read-chunk
actions or run the worker with larger limits on a new job after confirming
the cause; to relieve a signed capture limit, raise `--max-output` on a new
job. Never treat a truncated or partial result as success.

## Timeout and safe same-job retry

If `--wait` expires with no verified outer result:

- Exit `3`, `ok: false`, `mac_verified: false`, `resubmit_performed: false`,
  `error.code: "bridge_fetch_timeout"`, the original outer `job_id`, and
  `lan_job_status` (`unknown` or `waiting`, never `running`).
- `next_actions[0]` has `kind: "resume"` and the exact
  `python scripts/epic_read.py --job-id <JOBID> ...` command.
- Continue with that SAME outer `job_id`. Resume only calls `fetch_result`
  (read/verify result) and `job_status`/`peek_result` on timeout; it never
  publishes, overwrites the signed job, or submits a duplicate. The signed job
  file bytes remain unchanged, and no Lenovo checkout is needed.

For a nested `bridge_fetch_timeout` reported inside a verified worker result,
keep the preserved partial sections and inspect `worker_meta.failures` /
`worker_meta.recovery`; do not resubmit and use the recorded original
`job_id` with its owning read/resume path. Resuming the outer job only
re-fetches that same terminal outer result; it does not rerun the worker.
`read_result` is safe on the same job; `new_job` is only for a new request
after the failure or limit cause is addressed.

## Local verification

```text
python -m unittest discover -s tests/epic_read -p "test_*.py" -v
python -m unittest discover -s tests/epic_batch -p "test_*.py" -v
node scripts/check-file-tokens.mjs
```

The suites use temporary signed queues and offline fixture adapters only: no
live queue, Lenovo host, Jira/GitLab session, or secrets are touched.
