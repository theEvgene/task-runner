# Dell branch-only publication

`scripts/dell_lan/branch_push.py` stages a clean, pinned task worktree and
submits one reservation-backed signed import and push. It does not create an
MR. The user must authorize both import and push for this run. Prerequisites,
key custody and Lenovo worker are the same as [the Dell loop](dell-lan.md).
This route reads the exact remote target ref and performs no MR
operation. It never consults another checkout: the retired
`lenovo_flow_dir`/`DELL_LAN_FLOW_DIR` wiring is removed. Create or update
the MR afterwards with `t-gitlab create-mr`/`set-draft` via the signed
transport; verify CI with `t-gitlab pipeline-verify`.

Create a UTF-8 JSON config outside the checkout with explicit values:

```json
{
  "worktree": "C:/work/task",
  "shared": "//host/share",
  "queue": "//host/share/queue",
  "key_file": "C:/private/queue.key",
  "receipt_dir": "C:/private/receipts",
  "commit": "<40-hex selected commit>",
  "base": "<40-hex target base>",
  "branch": "feature/example",
  "target_branch": "team/main",
  "host": "git.example.test",
  "project": "group/example",
  "dialect": "powershell",
  "lenovo_skill_dir": "C:/tools/task-runner",
  "lenovo_driver_dir": "C:/tools/task-runner/scripts/dell_lan",
  "lenovo_python": "C:/tools/Python/python.exe",
  "lenovo_checkout": "C:/work/source",
  "lenovo_worktree": "C:/work/task"
}
```

Supply `target_branch` as the literal branch name. For example, `origin/release`
selects `refs/heads/origin/release` on the server.
Re-running the same configuration uses the job ID saved in `receipt_dir` before
submission. Keep that directory available on Dell. You can set `operation_id`
to name the intent. Reusing it with different inputs returns
`operation-intent-mismatch`. If the caller stopped as submission began and
the queue has no visible job yet, the status is `unknown`.

Optionally specify `reviewed_commit` to require its Git tree to equal the
selected commit tree; `expected_previous` pins a repeat import. The command
requires HEAD equal to `commit`, a clean worktree, the local `origin/<target>`
at `base`, and `base` as an ancestor. It uses the existing verified stager.

A verified rewritten-history publication adds `"history": "rewritten"` plus an
exact `rewrite` object (`artifact_sha256`, `plan_sha256`, `expected_old_sha`,
`expected_base_sha`, `tree_sha`) and authorizes `publish-rewrite`. In that mode
the worktree is the detached prepared artifact, `HEAD` need not equal `commit`,
and the old head need not be an ancestor of the new commit; the exact
`expected_remote_sha` lease and the reviewed tree still apply, and the owned
Lenovo worktree is reset to the artifact tip instead of asserting a
fast-forward. `isolated_push` is refused with rewritten history. Ordinary
fast-forward delivery is unchanged.

```powershell
& $py -X utf8 (Join-Path $checkout 'scripts/dell_lan/branch_push.py') --config <config.json>
```

`submitted` immediately returns the job id, request path and digest, and
stores the request binding in `receipt_dir`. A final `published` requires the
MAC-verified result and exact remote branch SHA. `unknown` forbids resubmission;
re-read the same id without another push:

```powershell
& $py -X utf8 (Join-Path $checkout 'scripts/dell_lan/branch_push.py') --config <config.json> --job-id <id>
```

For a terminal unknown result, add `--reconcile` to submit one signed read-only
probe of the same request and remote branch. The entry first re-reads the original
signed result: pending jobs do not start a probe, and a known success or refusal
is returned directly. It returns a new probe id; resume
that id if needed. The probe never imports, pushes or calls an MR API. Retain
the original job and reservation while its outcome is unknown. A timeout,
truncated result, failed push or unverifiable result remains unknown. A
pre-push refusal identifies the failed stage. The local driver additionally
reports operationId and dispatchState. A bound not_started refusal means
the child journal proves no queue dispatch (a prepared ID is not a submitted
job); the same configuration may be retried after correcting the local
condition. An attempted or unproven response is not proof of no dispatch.
The durable submitting marker is recorded after managed request checks
and immediately before the signed queue call.

For frontend checks, run from the task worktree using its pinned Node and its
own installed package. Use the absolute selector path from this checkout:

```powershell
mise exec -- node <task-runner>/scripts/dell_env/worktree-cli.mjs prettier --check <files>
mise exec -- node <task-runner>/scripts/dell_env/worktree-cli.mjs playwright <args>
```

The selector resolves the requested package from the task worktree and its
CLI from package metadata. Missing local dependencies fail clearly; it does
not install anything or select a parent checkout's dependencies. Neither a
browser test nor an install is mandatory for push.

Acceptance: exact selected commit and clean tree, base ancestry, optional tree
comparison, generated request binding, reservation-backed submission, same-id
signed recovery, and exact `refs/heads/<branch>` readback must all hold. No MR
operation is made on this route.

The entry emits compact JSON for submission, verified result, refusal and
recovery, including the job ID and next action. Use this output and the saved
job context to inspect the branch route; MR operation logs do not cover it.
