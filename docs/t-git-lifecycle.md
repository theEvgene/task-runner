# Source retention and local stack preparation

These commands extend the existing `t-git` entry point. Resolve `$py` and `$cli`
as shown in [t-git](t-git.md); commands work from another current directory.
Paths in configs are absolute. Help and JSON help come from the same command
specification as the parser.

## Retain the original GitHub source (`retain-source`)

Use this intent after canonical `t-gitlab merge-mr` has reported a missing
required approval for the linked MR. It preserves the original GitHub PR head
while the caller obtains that approval. It does not merge either provider or
claim to have evaluated GitLab approval itself.

```json
{
  "schema": "t-git-retain-source/1",
  "github_pr": "https://github.example/owner/app/pull/11",
  "gitlab_mr": "https://gitlab.example/group/app/-/merge_requests/22",
  "mapping_file": "C:/private/mirror-mapping.json",
  "expected_head_sha": "2222222222222222222222222222222222222222",
  "source_branch": "feature/a",
  "authorize": ["restore-source"]
}
```

```powershell
& $py -X utf8 $cli retain-source --config C:/private/retain.json --op-id retain-001 --plan
& $py -X utf8 $cli retain-source --config C:/private/retain.json --op-id retain-001
```

The configured repository pair is checked locally. On apply, the existing
`gh` context must prove the private mirror; the exact merged PR must identify
the supplied source branch and original head. A fork needs a separate route
and is refused. The original `head.sha` is used even after squash; the merge
commit SHA is never substituted for it.

An existing ref at that SHA is preserved without writing. An explicit HTTP 404
allows one create-ref request. An occupied name at another SHA returns exit 4,
both SHAs and an `input` action; it is never overwritten. Other HTTP failures
do not prove absence. A fresh exact-ref readback proves the result. The success
receipt says `source_preserved` and `merge_completed=false`; it includes an
input action to obtain the GitLab approval and recheck canonical merge gates.

The existing portable `StateStore` provides the operation lock and atomic
journal. An attempted-create marker is stored before POST. Reuse the same
`--op-id`, config and state directory after a timeout or crash: an attempted
operation only reads the remote ref and never repeats POST. A changed request
under the same ID is refused. A lost acknowledgement followed by an exact
readback proves the postcondition but leaves `creation_acknowledged=false`.
Completed replay is explicitly cached and retains the original observation
time; it is not proof of the branch's present state. Use a fresh explicit
operation for a later independent retention request.

The journal defaults to `~/.config/task-runner/t-git`; `--state-dir` can select
the same durable directory on all invocations. `--plan` performs local config
and mapping validation only; it performs no provider calls or journal writes.

## Prepare selected stack history (`stack-inspect`, `stack-prepare`)

The local source must already contain the pinned objects. The manifest names
every relevant parent relationship; branches are never discovered by titles
or rewritten implicitly. For example, `feature/a` was based on an older main
SHA and `feature/b` depends on it:

```json
{
  "schema": "t-git-stack-config/1",
  "repo": "C:/work/mirror",
  "base": {
    "ref": "refs/heads/main",
    "sha": "1111111111111111111111111111111111111111"
  },
  "branches": [
    {
      "ref": "refs/heads/feature/a",
      "head_sha": "2222222222222222222222222222222222222222",
      "parent_ref": "refs/heads/main",
      "parent_sha": "3333333333333333333333333333333333333333"
    },
    {
      "ref": "refs/heads/feature/b",
      "head_sha": "4444444444444444444444444444444444444444",
      "parent_ref": "refs/heads/feature/a",
      "parent_sha": "2222222222222222222222222222222222222222"
    }
  ],
  "rewrite": {"kind": "rebase", "refs": ["refs/heads/feature/a", "refs/heads/feature/b"]}
}
```

```powershell
& $py -X utf8 $cli stack-inspect --config C:/private/stack.json
& $py -X utf8 $cli stack-prepare --config C:/private/stack.json --plan
& $py -X utf8 $cli stack-prepare --config C:/private/stack.json --artifact-dir C:/private/stack-artifact-001
```

Replace every example SHA with an observed full commit SHA. `stack-inspect`
reports stale children. Preparation validates the graph and exact local refs,
then writes an independent disposable Git repository outside the source and
all of its Git directories. It never rewrites the source refs, index or files.
Unselected descendants are reported and stay unchanged. Unsupported history,
conflicting replay or drift causes a refusal, with no partial published result.

For an explicit squash, replace `rewrite` with this shape:

```json
{
  "kind": "squash",
  "ref": "refs/heads/feature/a",
  "commits": ["<first full SHA>", "<next consecutive full SHA>"],
  "parent_sha": "<exact parent SHA of the first selected commit>",
  "message": "Consolidate the selected change",
  "descendants": ["refs/heads/feature/b"]
}
```

Only a contiguous selected linear segment is supported. The squash verifies
the selected parent and exact final tree, including later commits on that
branch. Selected dependent branches are replayed in graph order, with delta
checks preserving paths, modes, binary changes, whitespace and line endings.
Merge commits and unsupported filters/submodules are refused, not flattened
or silently ignored. A failed operation does not leave a complete artifact.

The complete manifest has a SHA-256 digest and exact old/new local ref values.
`t_git.stack.verify_artifact(path, expected_digest=...)` verifies the manifest,
its request binding and prepared objects before a consumer uses it. The
expected digest must come from the preparation receipt, not from an untrusted
replacement manifest. The same check is exposed as a read-only CLI command:

```powershell
& $py -X utf8 $cli stack-verify --artifact-dir C:/private/stack-artifact-001 --artifact-sha256 <saved-artifact-sha256>
```

Use this to recover a completed preparation. Re-running `stack-prepare` with
an existing directory is refused; the directory is never overwritten.

**Publication is a separate, explicit intent.** The old ref values above prove a
local snapshot, not remote leases. `stack-publish` adds the missing owner:

```powershell
& $py -X utf8 $cli stack-publish --config C:/private/stack-publish.json --plan
& $py -X utf8 $cli stack-publish --config C:/private/stack-publish.json `
    --op-id <STABLE_ID> --plan-sha256 <REVIEWED_PUBLICATION_PLAN_SHA256>
```

The config schema is `t-git-stack-publish/1` with absolute `artifact_dir`,
`artifact_sha256`, `pair_config_file`, an optional absolute `state_dir`, and
`authorize`. Planning requires `authorize: []`; apply requires exactly
`["publish-rewrite"]`, a stable `--op-id`, and the review digest from the plan
receipt. Apply recomputes the plan from live evidence before the first write and
refuses a changed digest, dirty source worktree, stale stack pins, or an
incomplete artifact.

Each entry in the linked pair config must include the same fields used by
ordinary source delivery: `github_remote` (the named private mirror push
remote) and `delivery` with `lenovo_checkout`, `lenovo_worktree`, `receipt_dir`
(absolute paths; the receipt directory is local, outside the source and share)
and `dialect` (cmd or powershell). Keep each pair's own `authorize: []`; only
the outer publication intent authorizes rewriting. Both routes are required
even at plan time, for every layer, and a missing/invalid route refuses before
provider reads or writes. A read-only stack-inspect/stack-verify may consume
these same fields without using them to publish. After editing a pair config,
obtain a fresh publication plan; its digest binds the config bytes.

Layers publish in DAG order, and for each layer both providers are read, given
a fresh exact old-head and expected-target lease, written through the existing
owners, then read back before the next layer. GitHub reuses the private
`--force-with-lease` push; GitLab reuses the signed Lenovo branch owner. No new
transport exists, and ordinary fast-forward delivery is unchanged.

The durable journal is written before dispatch and stores each layer/provider
original child ID, expected old head, expected target, status, attempt count and
proven-refusal count. A fresh apply re-asserts the original local pins; a rerun
of the same config, op-id, plan digest and state directory instead binds the
stored plan and journal to the same private identities and route, revalidates
the plan against the verified artifact, and accepts a moved provider head only
for the side this operation already dispatched. Both sides still need the exact
live target and a head equal to the planned old or new head; any other head,
state, identity, route or journal shape is a typed refusal before any write.

A definitive pre-dispatch refusal (proof that nothing reached the signed queue)
releases only that child's own reservation, so the same operation may continue;
the typed reason and a bounded refusal count are kept, and further continuation
stops instead of dispatching again. A sent attempt that is refused is terminal
for that operation. An unknown response is never repeated: rerunning only reads
both providers back, and resumes the original child when it already holds the
planned head. A driver failure raised after dispatch is classified as unknown
and read back, not as invalid input. Paired evidence refusals from planning or
apply are returned as typed error codes with their exit code and details, never
as an internal error. There is no automatic rollback, ref delete,
blind force, MR/PR creation or gate bypass. These commands do not mark a PR/MR
synced or merged, update provider fields, retire legacy skills, or claim to
complete every requirement of issue #185.


## Link a stack to its provider pairs (read only)

Provide a separate absolute JSON file with schema `t-git-stack-pairs/1` and a `pairs` object mapping each full stack branch ref to one absolute `t-git-pair/1` config file. For example:

```json
{"schema":"t-git-stack-pairs/1","pairs":{"refs/heads/feature-a":"C:/private/pair-a.json","refs/heads/feature-b":"C:/private/pair-b.json"}}
```

Each pair config uses the stack's repository, its source branch and explicit parent as target branch, a shared private mirror mapping and named bridge route, and empty authorization. Every stack node must be linked, not only selected nodes. No title or naming heuristic establishes a dependency. Inspect and verify:

    t-git stack-inspect --config <ABS_CONFIG> --pair-config-file <ABS_LINKS>
    t-git stack-verify --artifact-dir <ABS_DIR> --artifact-sha256 <SAVED_DIGEST> --pair-config-file <ABS_LINKS>

Inspect proves each live open PR/MR identity and head/source/target ref against local pins. Verify also rechecks actual artifact parents, ordered deltas and selected squash range against the request, then emits an ordered `publication_plan` with expected old source leases on both providers, expected new parent, artifact and plan digests. A local dirty worktree or remote drift refuses the plan. `publication_ready: false` and `published: false` on this read-only receipt are intentional: publication happens only through the separate `stack-publish` intent above, which recomputes this plan from live evidence before its first write. Do not execute the plan as shell instructions. See the [handoff](agents/issue-185-handoff.md).
