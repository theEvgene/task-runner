# Paired source synchronization and merge evidence (partial #185)

The canonical entry remains t-git on Dell; GitLab reads and writes go through the existing named signed LAN route. This is not a continuous mirror. No new queue, credentials, or installed skill is introduced.

## Discover and plan

- t-git sync-pair --help --json
- t-git merge-pair --help --json
- t-git workflows

Both commands accept an absolute UTF-8 JSON config with schema t-git-pair/1. Required fields:

| Field | Meaning |
| --- | --- |
| github_pr, gitlab_mr | Exact existing PR and MR HTTPS URLs |
| mapping_file | Absolute existing mirror-mapping/1 JSON |
| repo | Absolute local project worktree containing both heads, bases, and any merge commit objects; no implicit network fetch |
| source_branch, target_branch | Exact branch names, identical for the mapped pair |
| bridge_config, bridge_target | Absolute t-lan profiles JSON and explicit named target |

For sync-pair specify direction as github-to-gitlab or gitlab-to-github. Set authorize to ["sync-source"] only after the user authorizes the operation. For a GitHub destination specify github_remote, the name of the one verified HTTPS mirror push remote. For a GitLab destination provide delivery with lenovo_checkout, lenovo_worktree, receipt_dir (absolute owned paths outside the project/share), and dialect. The existing branch publisher enforces its worktree, remote-target and ancestry prerequisites.

Run plan with the stable operation ID:

    t-git sync-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan

Plan reads both providers, the mapping and the local Git objects, but does not publish. It returns plan_sha256, snapshots with both head and target SHAs, relation, changed_fields and blockers. Metadata is compared by SHA256 of title/body and explicit draft state. GitLab's Draft/WIP prefix is normalized on draft MRs; null body and empty body are equivalent. Raw descriptions are not put in pair receipts. Equal or fast-forward history, equal bases, matching metadata, private same-repository GitHub identity and non-fork GitLab identity are required.

The relation is one of equal, fast-forward, reverse-fast-forward, patch-equivalent, diverged or unavailable. For non-ancestor heads, patch-equivalent is proven only when each pinned target is an ancestor of its own head and both target trees and both head trees are equal. This proves an identical net change, not commit order or ancestry. Unlike base trees leave patch equivalence unavailable rather than guessing from whitespace-insensitive patch IDs. The history_evidence object exposes the ancestry results, exact tree hashes when compared, or a typed reason for missing/unreadable local evidence. Patch-equivalence, divergence, reverse direction, base conflicts and unavailable history never authorize a rewrite.

The metadata_plan lists changed fields with the expected destination and desired source digests (or draft booleans); it carries pair_metadata_write_unproven when a metadata change would be needed. No provider metadata CAS has been established by this route. A fresh read followed by an unconditional update is not a conditional write. Resolve the differences on the providers through a separately authorized action, then create a new plan. The rejected plan is not an apply action.

Missing or shallow history yields exit 3, relation unavailable, the observed provider snapshots, and a read-only plan next action. Acquire the pinned local objects separately and replan; the unavailable plan cannot authorize a write. A saved operation that already dispatched still uses its original pin and readback-only recovery. Unstarted plans produced before these extra digest-bound evidence fields were introduced must be regenerated.

A read-only plan may be inspected before authorization. When a write requires
consent and it is absent, the next action is input with required_authorize;
update the config only after explicit consent, then run a **new plan** because
the config and authorization are digest-bound. A read failure without a pinned
plan offers a read-only plan retry, not an apply or resume.

Apply only the reviewed plan with the unchanged authorized config:

    t-git sync-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan-sha256 <PLAN_SHA>

Keep the same config, digest, op-id and state-dir on recovery. GitHub marks an attempt immediately before push. For GitLab, the parent reserves the original child ID before launching the driver (dispatch_pending); the child's locked journal records submitting only after local and managed request checks, immediately before the signed queue call. A bound not_started refusal clears the pending delegation and keeps the original plan retryable with the same op-id. A missing, malformed, or ambiguous driver response leaves the reservation in place: the parent may read back, but never launches another push. Unknown dispatched effects are never dispatched again and only provider readback can complete them. Completed replay is a cached receipt, not a new observation. Source-ref push uses an explicit lease and full SHA; GitHub writes and Lenovo delivery are independently reread. There is no distributed transaction: concurrent changes on the other provider or in metadata after the source-ref CAS result in unknown/blocked readback, not rollback or success. No target base or user branch is overwritten.

## Merge evidence and retention

For merge-pair use the common fields and an absolute profile_file plus profile_sha256 (the existing required-check profile) if GitHub is merged but GitLab is open. Set authorize to ["restore-source"] only with explicit permission for create-only preservation of the original GitHub source.

    t-git merge-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan
    t-git merge-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan-sha256 <PLAN_SHA>

Success requires both providers to report merged, matching original heads, proven reachability of each merge commit from its live target ref, and equal merge and current target tree hashes. Equal SHA alone does not establish a merge. With explicitly missing required approval on the exact GitLab head, the existing retain-source helper can preserve or recreate the original GitHub PR head, never the merge SHA and never overwrite an occupied different ref. The result remains blocked and requests approval. The same operation ID cannot authorize a different original head or replay an unknown mutation. A verified source-retention result remains blocked for merge and is replayed as a cached historical receipt with the original plan digest. After an interrupted response, recovery reuses the same retain-source journal and accepts only the pinned missing source ref becoming the exact original head.

For an explicitly requested native completion, set `"completion": true` in the same pair config. Start with `authorize: []` for read-only planning. For GitLab → GitHub authorize `["complete-merge"]`; for GitHub → GitLab authorize `["complete-merge","restore-source"]` and provide the pinned required-check profile. Replan after consent; apply the resulting digest with the same operation ID and state directory. A missing required approval preserves or creates only the original source SHA and returns input; after actual approval, resume that authorized operation with the original digest. SHA or metadata drift refuses a stale plan. Existing configs without completion keep the verification/retention-only behavior.

The supported completion is deliberately narrow: one merged side, identical original head, open linked destination, destination target ancestor of both the head and the completed merge, and identical original-head/completed-merge/current-completed-target trees. The native squash must produce a real merged PR/MR. No target push, synthetic commit, force rewrite, or approval bypass. Native APIs compare the head SHA; target state is freshly observed, not an atomic target lease. Concurrent target changes are not overwritten and incompatible readback cannot produce success. GitLab rechecks strict readiness and the exact MR/ref digest on Lenovo via the opt-in `merge-mr --pair-state-sha256` guard; ordinary merge-mr is unchanged. An unknown write is reconciled by reading both providers with the original ID, never by redispatching merge. If the merge commit object is missing locally, obtain it through the authorized read-only route, then resume; do not infer tree equality from SHA or provider response. Verified pair state is not attribution of the write to this caller.

The signed child may also prove that its guarded merge never reached the single PUT. The parent accepts that proof only when the receipt names the same child operation as the persisted reservation, the same destination MR and expected head/target, carries the identity digest it was reserved with, reports one of the guard's pre-submit codes, and states `error.details.mutation_attempted: false`. Its `mr_url` is read from those details; a missing top-level `mr_url` is expected. On that proof the parent releases the reservation exactly once, keeps the child ID, reason, job and identity digest under `merge_release`, increments `merge_attempt`, and returns a blocked receipt with `merge_not_started: true` and an apply-shaped resume of the same reviewed digest. The first attempt keeps the original deterministic child ID, including across upgrades. Each later attempt incorporates its attempt number into the ID because the failed bridge record is terminal on Dell. A refused ID is never reused. Resumption is bounded by `MAX_MERGE_ATTEMPTS` (8), after which the operation stays blocked as `pair_merge_attempt_limit`. A missing, mismatched, unknown-outcome or transport-failed receipt keeps the reservation and reports `unknown`: it is never treated as not started, never releases the reservation and never produces a second write.

Metadata mutation, broader base reconciliation, automatic resolution of
discussions, and skill retirement are not implemented. Rewritten stack
publication is a separate explicit `stack-publish` intent with exact
per-provider leases and a durable per-layer journal; it is not part of
`merge-pair`. See [remaining acceptance and handoff](agents/issue-185-handoff.md).

## Legacy discovery inventory (review only)

| Existing entry | Canonical overlap | Unique behavior retained / decision |
| --- | --- | --- |
| mirror-mr | t-git compare/deliver and paired-source intent | Import/mirror existing open and merged MR history; parity not proven, retain |
| dell-lan-local-dev | t-git deliver and deps-restore; t-gitlab apply-commit | Full task checkout / first-import, local and host-specific delivery flows; parity not proven, retain |
| t-gitlab | t-gitlab | Canonical corporate MR/CI CLI; retain |
| t-git | t-git | Canonical paired orchestration; retain |
| t-lan and lan-task-bridge | signed generic queue | General queue/worker scenarios independent of Git; retain |
| t-jira | t-jira | Jira and existing ownership-safe migration; unchanged |

No installed links/copies or rollout rules have changed. Ownership-safe preview, migration, readback and rollback still require proof of parity and separate acceptance.

## Validation and limitations

Local Linux contract tests: tests/t_git/test_pair_history.py, tests/t_git/test_pair_core.py, tests/t_git/test_pair_actions.py, tests/t_git/test_pair_complete.py, tests/t_git/test_pair_merge_refusal.py and tests/t_gitlab/test_pair_state.py. The new history fixture checks exact net-change equivalence, ancestry and byte-level differences; CLI action tests check that unavailable history and conflicting metadata cannot yield a rejected apply action. The new core tests use real local Git objects and a real disposable bare remote for exact-lease acceptance/refusal; provider and operation-store fixtures are doubles. The MR evidence tests use provider doubles. These do not prove native Windows/SMB, live credentials, full CLI integration or the real signed bridge. Run the existing full affected selector and standalone agent evals on a verified checkout before merging. See PR verification for actual run counts and open acceptance items.
