# t-gitlab CI workflows and Playwright artifacts

See the [t-gitlab guide](t-gitlab.md) for command discovery and host routing.

## CI investigation and retry

- `overview` returns current-SHA pinned pipeline status, compact `discussions` unresolved resolvable count across all pages, bounded regular failed job summaries/IDs (with `failed_jobs_chunks` + `read-chunk` when many fail), and separate `failed_triggers` without emitting unsupported `job-log`/`job-retry` actions for trigger bridges or unpinned jobs.
- `job-log --url <MR_URL>` ALWAYS pins the job commit against the current MR head SHA (plus `--expected-sha` if also supplied), strips ANSI escapes, redacts secrets, caps `tail_preview` bytes, and writes chunks; `--host <H> --project <P>` without `--url` runs historical/project-only mode (`sha_verified: false` unless `--expected-sha` is passed).
- `job-retry` proves pre-POST that the job is `failed`, not retried, latest attempt for its name, and (when `--url` passed) belongs to the exact requested MR's current pipeline and SHA; it persists the baseline before POST and verifies the returned `new_job_id`. Without that identity, recovery remains unknown.

## Multi-MR summary, post-push wait, and explicit merge

- `mr-summary --url <MR_URL> --url <MR_URL> [--max-mrs N] [--profile-file <PROFILE_JSON>]` is read-only and returns one `results[]` entry per caller-supplied MR. Each entry carries the observed head SHA, latest SHA-pinned pipeline, approvals, merge blockers, required approval/CI checks, failed jobs, and completeness. An unavailable or incomplete MR is isolated in its own entry and never erases the other results. `--profile-file` adds the strict `pipeline-observer-checks/1` verdict at each observed head.
- `ci-wait --url <MR_URL> --expected-sha <PUSHED_SHA> [--max-polls N] [--interval-seconds S]` polls only the pipeline for that exact SHA. It distinguishes `absent`, `pending`, `failed`, `passed`, `unknown`, and `head_drift`; a terminal verdict or drift stops polling. Failure output includes SHA-verified failed job IDs plus ready `job-log` and `job-log --attempt-summary` evidence commands. `--max-polls` is 1-60 and `--interval-seconds` is 0-60.
- `merge-mr --url <MR_URL> --expected-sha <SHA> [--squash|--no-squash] [--remove-source-branch|--keep-source-branch] [--profile-file <PROFILE_JSON>]` checks head identity and sends one native PUT `/projects/:id/merge_requests/:iid/merge` with `sha`, `squash`, and `should_remove_source_branch`. GitLab enforces policy; approval, discussion and CI reads are not prerequisites. `--profile-file` opts into a caller-requested CI gate. Head drift or explicit profile failure blocks before PUT. Validate and the signed worker preserve controls. The durable attempt marker precedes PUT; unknown results use same-op read-only replay/`resume`. Verification requires the matching head and acknowledged result SHA; otherwise attribution remains unknown. No approvals, resolves, retries or policy bypass.

## Dell-owned CI wait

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

## Verified Playwright artifacts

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
{
  "schema": "t-gitlab-job-artifacts/1",
  "parent_pipeline_id": 12,
  "child_pipeline_id": 13,
  "pipeline_id": 13,
  "job_id": 24,
  "pairs": [
    {
      "test_id": "spec-id:chromium",
      "attempt": 0,
      "baseline_path": null,
      "baseline_mapping": "unresolved",
      "retry_actuals": "different",
      "images": { "actual": { "file": "0001-actual.png" } }
    }
  ]
}
```

Refusals include `artifact_head_changed`, `job_provenance_unverified`,
`artifact_duplicate_entry`, `artifact_archive_invalid`, `artifact_path_unsafe`,
`artifact_limit_exceeded` and `artifact_transfer_unverified`.
