# t-git sync-base

Explicit base-only operation; GitLab remote is authoritative, never a Lenovo
checkout ref. Existing deliver, compare and pair routes are not changed.
No PR/MR merge, default-branch discovery, scheduler or implicit target update.

The owner supplies a private mirror mapping (existing mirror-mapping/1),
a credential-free HTTPS GitLab remote URL and one branch. The config must
be an absolute file outside checkout-managed artifacts. Example (replace
paths, mapping, identities, and all five digest pins from a trusted deployment):

~~~json
{
  "schema": "t-git-sync-base/1",
  "authorize": ["sync-base"],
  "gitlab_remote": "https://gitlab.example/group/project.git",
  "github_host": "github.com",
  "github_repo": "owner/private-mirror",
  "mapping_file": "D:/config/mirrors.json",
  "branch": "main",
  "anchor_repo": "D:/mirrors/project",
  "github": true,
  "local_repos": ["D:/mirrors/project"],
  "first_import": {
    "queue": "D:/lan/queue",
    "shared": "D:/lan/shared",
    "key_file": "D:/secure/lan.key",
    "key_format": "raw",
    "expected_lenovo_driver_sha256": "<64 hex>",
    "expected_dell_driver_sha256": "<64 hex>",
    "expected_lenovo_common_sha256": "<64 hex>",
    "expected_dell_common_sha256": "<64 hex>",
    "expected_bridge_sha256": "<64 hex>"
  }
}
~~~

Set github=false to select only the explicitly listed local refs; an empty
local_repos selects only GitHub when github=true. GitHub is still observed.
All selected local repos must identify the mapped remote through origin.
A dirty worktree or a checked-out target branch (including a linked worktree)
blocks the update. Switch to a clean non-target branch only through the owner's
normal Git procedure, then create a fresh plan with a new `--op-id`. Never
reset a working tree.

1. Use the existing [remote first-export procedure](first-import.md) for the
   exact configured URL and refs/heads/branch, with a unique request token;
   submit the generated command through the signed LAN bridge. Keep JOBID.
   Do not run first-import into the mirror or reuse a local Lenovo base export.
2. Run `t-git sync-base --config <ABS_JSON> --op-id <ID> --source-job-id <JOBID> --plan`.
   Inspect source SHA, GitHub SHA, local target SHAs/blockers, and plan_sha256.
3. After reviewing the plan obtain a distinct signed first-export job for the
   same remote/ref, started after the plan. Then run
   `t-git sync-base --config <ABS_JSON> --op-id <ID> --source-job-id <NEW_JOBID> --plan-sha256 <PLAN_SHA>`.
   Use the same state directory (optional --state-dir; outside repos/share/queue).

The first-import verifier checks all five trusted pins, MAC, exact job command
and token, remote/ref, manifest, bundle length/hash and imported tip. Source
proof is fresh for at most 300 seconds; plan/apply use distinct observations.
A concurrent remote change after the last signed observation is not an atomic
cross-provider transaction. If a new source SHA is observed, replan under a new
`--op-id` rather than overwrite. Fixture provenance cannot authorize publication.

Plan never writes a target. Apply checks the private mapping and exact old SHAs
again, proves ancestry with full history, stages in refs/task-runner/sync-base/
and applies only fast-forward. GitHub uses the existing exact SHA lease
(--force-with-lease with a proven ancestor and explicit refspec); it cannot
authorize a non-fast-forward or an unpinned rewrite. Local update-ref is CAS
against the reviewed old SHA, never directly fetches into a checked-out branch.
Do not concurrently switch branches in selected local repositories.
Each write attempt is durable before dispatch; independent readback is required.

Receipts: planned/blocked, synced, no-op, partial, unknown. write_attempts
counts durable attempts, verified_updates counts attempted refs independently
read back at desired SHA. A blocked plan is final for its op-id: it can be
neither planned again nor applied, so `next_actions` carries a new `--op-id`
and `--plan`; fix the reported blocker, obtain fresh signed evidence, and
replan. On unknown or partial, inspect the receipt, then use the same plan
digest/op-id/state-dir with fresh signed source evidence.
An attempted write is readback-only even when the previous command lost its
response. If a ref remains at old or an unexpected SHA, do not replay it.
A completed replay returns a cached historical receipt, not a fresh read.

Offline topology: `python -m unittest discover -s tests/t_git -p test_sync_base_core.py -v`
and `python -m unittest discover -s tests/dell_lan -p test_sync_base_source.py -v`.
The latter uses the existing signed first-import fixture. The full t_git and
first-import suites remain acceptance checks; do not infer live permissions
or live provider behavior from fixtures.
