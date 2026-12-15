# `t-git mirror-pr` — GitHub PR to GitLab Draft/Ready MR

`mirror-pr` is the high-level orchestrator symmetric to `mirror-mr`. It
mirrors one private GitHub PR onto the canonical corporate base and produces a
verified GitLab Draft MR (or, only when explicitly requested and proven clean,
a Ready MR).

## Canonical base model

```
GitLab remote master
  -> GitHub mirror master
  -> GitHub feature branch
  -> Draft PR
  -> GitLab feature branch
  -> Draft MR
  -> Ready MR (only with --ready-if-clean after proof)
  -> GitLab merge
  -> GitHub mirror
```

Every arrow is fail-closed and verified by fresh readback before the next
step. The remote GitLab base is authoritative; the GitHub mirror master must
match it before any feature branch or MR write. Automatic Ready/Draft removal
is forbidden until content equivalence is proven.

## Usage

```powershell
# Read-only plan (no provider writes, no state directory)
& $py -X utf8 $cli mirror-pr --pr 29 --config C:\abs\mirror-pr.json --plan

# Draft MR, squash the PR change set onto the fresh base
& $py -X utf8 $cli mirror-pr --pr 29 --config C:\abs\mirror-pr.json `
  --draft --squash --op-id mirror-29 --state-dir C:\abs\state

# Promote to Ready only if equivalence is proven and checks are clean
& $py -X utf8 $cli mirror-pr --pr 31 --config C:\abs\mirror-pr.json `
  --ready-if-clean --op-id mirror-31 --state-dir C:\abs\state
```

`--pr` accepts a PR number or full https GitHub PR URL belonging to the
configured private mirror repository. `--draft` (default) and
`--ready-if-clean` are mutually exclusive. `--op-id` is optional; when omitted
the CLI generates one. `--squash` prepares a single replayed commit on the
fresh base instead of preserving the PR commit sequence.

Invalid arguments, missing config, unreadable/mismatched mapping, or an
unavailable declared LAN route exit `2` before any adapter/runner call or
state-directory creation.

## Config (`t-git-mirror-pr-config/1`)

Required fields:

- `schema`: `"t-git-mirror-pr-config/1"`
- `github_host`, `github_repo`: private mirror repository (for example
  `github.example`, `owner/app`)
- `gitlab_remote`: https GitLab project URL used for `git ls-remote` and base
  sync (`.git` suffix allowed)
- `mapping_file`: existing `mirror-mapping/1` JSON pairing the repositories
- `repo`: absolute local mirror repository holding both provider objects
- `bridge_config`, `bridge_target`: declared signed LAN route to Lenovo
- `delivery`: owned delivery settings (`lenovo_checkout`, `lenovo_worktree`,
  `receipt_dir`, `dialect`), validated before any runner call

Optional fields: `base_branch` (default `master`), `github_remote`,
`gitlab_mr_url`, `gitlab_state_dir`.

All absolute paths, mapping proof, owned-delivery paths, and route settings
are validated locally before an adapter can issue a provider or runner call.
The config and mapping file SHA-256 digests are bound into the durable journal.

## Mandatory checks

1. **Base freshness** — before feature branches/MR publish, and again before
   each write: GitLab remote base must equal the GitHub mirror base and any
   recorded expected base SHA. Stale bases refuse with
   `mirror-pr-stale-base` (exit `4`).
2. **Change-set composition** — the rewritten branch is compared relative to
   its old and new bases: changed file paths and normalized diff digest must
   match exactly. Extra or missing paths/diff changes refuse with
   `mirror-pr-extraneous-change` / `mirror-pr-change-set-mismatch`.
3. **Content equivalence** — after both branches and the MR exist, both
   providers are re-read. Exact head SHA match is the fast path; otherwise
   equal final/base trees or equal normalized change-set digests prove
   `tree-equivalent` / `patch-equivalent`. Unproven evidence is exit `3`;
   divergence is exit `1`.
4. **SHA drift re-read before write** — every branch/base observation is
   re-read immediately before a write and compared to the expected exact SHA.
   Drift refuses with `mirror-pr-sha-drift` (exit `4`) before any push.
5. **Isolated rewrite proof** — rebase/squash runs only in a fresh scratch
   repository; source refs and worktree are untouched. Conflicts,
   non-linear/divergent history, replay delta changes, and missing objects
   refuse before publication.
6. **Draft/Ready gate** — `--ready-if-clean` promotes only when equivalence is
   proven, composition is clean, no conflicts are reported, and GitLab/GitHub
   checks are clean. Otherwise the MR stays Draft and the result is
   `outcome: "draft_only"` (exit `1`). Marking Ready or removing Draft without
   proven equivalence raises `mirror-pr-draft-removal-forbidden` (exit `1`).

## Result and idempotent resume

Success prints one compact JSON object (`schema: t-git-mirror-pr/1`, `ok: true`,
`outcome: "mirrored"`) with `pr`, `mr`, `links`, `plan`, `checks`, `steps`,
`sync`, `mode`, `ready_applied`, `draft`, `resumed`, and `cached`.

The durable journal is keyed by `--op-id` under `--state-dir`. Same-op resume
reuses the saved plan and verifies branch/MR state by readback:

- An attempted write with unproven outcome is `outcome: "unknown"` (exit `3`).
  Re-run the same command/op-id/state-dir; if readback proves the write
  landed, the step is marked `verified` and never repeated.
- MR creation is idempotent: lookup by deterministic child operation ID and
  source/target branch identity finds the existing MR; a second create is
  refused when a previous create attempt is unproven and no MR is found.
- Completed operations replay their saved receipt with `cached: true` and
  `resumed: true` without new provider writes.
- Reusing an `--op-id` with a different PR/mode/squash/base binding refuses
  with `mirror-pr-operation-request-conflict` (exit `4`).

## Related routes

- Base synchronization primitive: [t-git-sync-base.md](t-git-sync-base.md)
- Linked repository mapping and read-only `compare`: [t-git.md](t-git.md)
- The workflow stops at the verified Ready MR; GitLab merge stays a separate
  guarded route (`t-gitlab merge-mr`), and mirror completion remains separate.
