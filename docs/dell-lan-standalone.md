# Dell LAN standalone transfer and branch push

Two narrower runs that reuse `docs/dell-lan.md` alongside its composed
`publish` route (base export, task work, bundle staging, signed
queue, SHA pins, and per-action consent all work exactly as documented
there). Canonical drivers: `scripts/dell_lan/` (stdlib only). Tests:
`<python> -m unittest discover -s tests/dell_lan -p "test_dell_transfer_only.py"`
plus `-p "test_dell_publish_existing.py"` (disposable fixtures: two local
Git repositories, one bare remote, the real signed queue; no network).

## 1. Standalone transfer: branch import without publication (#42)

When only the branch move is needed, Dell writes a `transfer` request
instead of `publish` (same staged bundle and manifest, same
`--expected-base`/`--expected-commit`/`--expected-previous` pins, but no
MR metadata and `--authorize import[,reconcile]` only):

```text
python scripts/dell_lan/dell_request.py transfer \
  --dialect <cmd|powershell> \
  --shared <lan-share> --token <16hex> \
  --lenovo-skill-dir <abs-dir-on-lenovo> \
  --lenovo-driver-dir <abs-dell-lan-dir-on-lenovo> \
  --python <abs-python-on-lenovo> \
  --manifest <lan-share>\transfer-<16hex>.manifest.json \
  --bundle <lan-share>\transfer-<16hex>.bundle \
  --expected-base <base-sha> --expected-commit <task-commit> \
  [--expected-previous <prior-task-sha>] \
  --branch <task-branch> \
  --authorize import \
  --lenovo-checkout <abs-lenovo-checkout> \
  --lenovo-worktree <abs-lenovo-task-worktree> \
  --request-name transfer-request-<16hex>.json --command-file <command-file> \
  --repo <source-copy>
```

On Lenovo the single command runs `lenovo_transfer.py`, which reuses the
combined route's intake (`lenovo_bundle`: digest check, manifest
re-verification, one-time compare-and-swap `import_once`) and stops: the
result carries the worktree path, branch name, and verified SHA
(`import.commit`), with `push`/`mr` left empty as the visible proof that
nothing was published. A repeat names `--expected-previous`; mismatch,
dirty state, or a rewrite is refused without moving anyone else's
branch, and an unreadable post-move state is `unknown` (exit 3): keep
the slot and reconcile with the same command plus `--reconcile` (needs
`reconcile` in `--authorize`), which observes the branch/worktree heads
and writes nothing. Dell consumes either result through the existing
`dell_readback.py` path: the signed job and result envelopes must bind the
same job id, the driver command must be the documented transfer driver, and
the returned branch, commit, worktree ownership, and clean state must match
the requested pins. Keep the two worktree bindings distinct: pass the local
Dell task worktree as `--worktree` and the requested Lenovo task worktree as
`--lenovo-worktree`. The former must be registered in the Dell anchored copy
at the task commit; the transfer result must report the latter exactly. A dirty
or unreadable reconciliation remains `unknown`;
keep the same job slot and never submit a blind duplicate.

Submit the generated command through `scripts/dell_lan/dell_managed_submit.py`
(same documented form as `docs/dell-lan.md` section 6): pass the request, its
`requestSha256`, the `commandFile`, and `receiptScriptPath` from the writer's
JSON output, and its `expectedCwd` as `--cwd`. The entry claims the request's
explicit worktree _and_ its `lenovoCheckout` (the ref store both routes write)
and publishes the signed job and its reservation together; a request that
fails the digest, schema, worktree/checkout, revision, or command binding
refuses before any queue write, and a conflicting worktree or a shared
checkout is refused by the referee (exit `2`). A `--cwd` that is not the
request's checkout refuses (exit `2`, `cwd-unbound`), because the job's real
target is the digest-bound request, never the operator's directory. The worker
refuses a provable working-directory difference before spawning; without an
expectation the target stays `unverified-target`, never verified. Readback
authenticates that exact receipt-script path from the signed job envelope (it
reads no expected working directory); a matching basename elsewhere is not
accepted. A published job whose reservation proof cannot be read exits `3`
with the same `JOBID` line and an `outcome: unknown` receipt that forbids a
resubmit.

## 2. Standalone push of an existing Lenovo branch (#43)

When the branch already exists on Lenovo at exactly `--expected-commit`
(e.g. after a standalone transfer), Dell writes a `publish-existing`
request: no bundle, no re-import, no MR write. MR title fields stay on
Dell for the later `t-gitlab create-mr` step:

```text
python scripts/dell_lan/dell_request.py publish-existing \
  --dialect <cmd|powershell> \
  --shared <lan-share> --token <16hex> \
  --lenovo-skill-dir <abs-dir-on-lenovo> \
  --lenovo-driver-dir <abs-dell-lan-dir-on-lenovo> \
  --python <abs-python-on-lenovo> \
  --expected-base <base-sha> --expected-commit <task-commit> \
  --branch <task-branch> --target-branch <base-branch> \
  --host <remote-host> --project <group/project> \
  --state <draft|ready> \
  --authorize <push[,reconcile]> \
  --lenovo-checkout <abs-lenovo-checkout> \
  --lenovo-worktree <abs-lenovo-task-worktree> \
  --request-name publish-existing-request-<16hex>.json \
  --command-file <command-file> \
  --repo <source-copy>
```

On Lenovo `lenovo_publish_existing.py` verifies the branch ref and the
worktree HEAD both equal `--expected-commit`, runs the branch preflight
against the exact remote target ref, pushes the exact commit with a
SHA-verified readback, and stops: no MR is created or changed here. Run
`t-gitlab create-mr`/`set-draft` afterwards for the MR, and
`t-gitlab pipeline-verify` for the strict gate. SHA checks and per-action
consent are the same gates the combined route enforces; nothing here
re-implements the GitLab client or the queue. Its sealed result is also consumed by
`dell_readback.py`: the authenticated `lenovo_publish_existing.py` envelope
is unwrapped as a branch-only push proof (task SHA, project, source/target
branches; MR state via `t-gitlab`). Timeout, truncation, an
exit-3 result, or a driver `unknown` outcome keeps the same job id for safe
recovery.

As with transfer, bridge submission must carry the request writer's returned
`receiptScriptPath`; this binds the sealed result schema to the exact
standalone publication driver.

## 3. One-command transfer and branch push (#45)

The `publish` command documented in `docs/dell-lan.md` is the composed route:
its driver reuses the same bundle validation/import plus SHA-verified branch
push. Its structured result returns
`import.worktree`, `import.branch`, `import.commit`, and the observed pushed SHA
(branch-only; MR steps run via `t-gitlab`).

Timeout, truncation, or exit 3 keeps the job
slot; run the read-only reconciliation before any new writer.
Marking a specific existing MR Ready is a separate `t-gitlab set-draft --ready`
step after Dell-side history, gate, and description checks pass; it
performs neither transfer nor branch push.

## Boundaries

Same as the combined loop: no second queue and no new transport;
secrets travel through `--key-file` only and every driver refuses a key
it cannot prove is outside the checkout, the queue, and the shared
folder; receipts follow the sharing rules of `docs/dell-lan.md`.
