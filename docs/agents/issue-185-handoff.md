# Issue #185: remaining work and acceptance handoff

Reference: [issue #185](https://github.com/theEvgene/task-runner/issues/185), [PR #208](https://github.com/theEvgene/task-runner/pull/208). Base of this PR: `1a7b2760f405d4e70076b1a5062d9f9584371af7` (includes earlier #198/#200/#202 work). Use the actual PR head, not the initial #208 head. #205 was checked and is closed/merged (head `2749f5e496fc9b5c98f43f603ce86e43040835a5`); check its merge revision and integration on the current main before changing approval evidence. Its authorization route is not proof of acceptance of the paired mechanism.

## Status by original criteria (do not mark issue complete)

| AC | Delivered in #208 or retained | Remaining evidence/work |
| --- | --- | --- |
| 1 | Existing mapped source fast-forward | Conditional metadata in both directions |
| 2 | Head/base anchors, exact net patch/tree evidence, conflict and unavailable cases | Run complete consumer-boundary acceptance, including all metadata conflict directions |
| 3 | Existing source-ref readback; metadata differences refuse | Authorized metadata readback, partial progress and same-op recovery |
| 4 | Narrow native GitLab → GitHub squash completion for provably matching trees | Broader safe base reconciliation; live/provider adapter acceptance |
| 5 | GitHub → GitLab completion uses exact source head, strict gates and existing create-only retention | Signed bridge/Lenovo acceptance and native race behavior |
| 6 | Same ID resumes after approval and unknown outcome; verified provider states and trees, no redispatch | Prove dispatch-not-started recovery and complete CLI/transport matrix |
| 7 | Local DAG now links exact open private PR/MR and remote pins via stack-inspect | Confirm provider adapter/CLI contracts in full checkout |
| 8 | Verified rewrite artifact, ordered paired lease plan and explicit journaled publisher | Native signed delivery and full provider-boundary execute/recover acceptance |
| 9 | Selected squash proof and same ordered publication executor | Native provider readback and partial-stack acceptance |
| 10 | Existing refusal before non-atomic resolve retained | Open: prove conditional discussion mutation or obtain separate agreed manual criterion |
| 11–12 | Existing guarded retry and strict post-action readback not replaced | Rerun affected regressions including approval drift |
| 13 | Discussion synchronization remains out of scope | Do not implement |
| 14 | Static source inventory below | Reconcile against installed owned entries and every current reference |
| 15–16 | No discovery removal or installer mutation | Parity, owned reversible migration, separately authorized two-host acceptance |

This PR implements additional code and offline policy tests, not the full issue. No complete AC is certified against the whole acceptance matrix in this environment. No live corporate write or host rollout was attempted.

## 1. Conditional metadata owner (AC1–AC3)

Read `scripts/t_git/pair_core.py`, `pair_history.py`, `pair_adapter.py`, `t_gitlab/pair_state.py`. Preserve existing source publication and journal. Use a digest-bound explicit source/destination field plan, not timestamps or title matching. Preserve raw title/body only in authorized private transport; diagnostics contain digests and sizes only. A title prefix/draft translation must be tested separately.

Provider capability is not assumed. [GitLab update MR API](https://docs.gitlab.com/api/merge_requests/#update-a-merge-request) documents lock_version for title/description from 19.7; check deployed version and actual rejected stale-version write on a separately authorized fixture, and establish whether draft representation is covered. [GitHub REST conditional requests guidance](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests) does not generally support conditional unsafe methods; [update PR](https://docs.github.com/en/rest/pulls/pulls#update-a-pull-request) and Draft/Ready require explicit evidence of safe conditional mutation. Do not equate If-Match, updated_at, repeated GET, a client lock or expected head SHA with atomic metadata CAS. If the deployed providers cannot establish CAS or equivalent, return typed blocked/input and obtain a separately approved revised criterion; do not silently weaken it.

Where supported, persist per-field expected/desired digests, provider version, authorization, intent ID and original jobs before dispatch; check exact pair/private route and field versions before each write. Re-read both objects after each effect. On resume classify each stage as unchanged/proven applied/unknown/conflict; never reissue unknown mutation. Test both directions, Draft prefix, simultaneous edits, stale plan, mutation-time drift, lost response, partial title/body/draft apply, no extra write, and no secret/plain description in receipts.

## 2. Completion (AC4–AC6)

Read `pair_complete.py`, `pair_complete_io.py`, `pair_merge_guard.py`, `core_merge.py` and prior retention journal. `completion:true` is explicit opt-in. The implemented subset has identical original heads and provable same resulting trees and native squash, with no target ref push. Expand only where the intended target tree and preservation of independent target changes are proven. Never fabricate merged state, use a synthetic empty commit, close PR, or override policy. Native APIs compare head SHA, not atomic base versions; verify the target-race contract in an authorized test pair. If incompatible, stop with typed input. Preserve target ancestry and both provider states. Acquire missing merge objects by the normal authorized read-only route, then same-ID readback.

For GitLab destination, verify current profile, approvals, discussions and mergeability on Lenovo; ordinary merge-mr still delegates to GitLab. Exercise exact `--pair-state-sha256` propagation through parser, signing, dispatch and worker; stale state before PUT must cause no PUT. Add signed child status proof for a definite not-started refusal after parent reservation (e.g. rejected pre-submit guard); only this proof may allow bounded resumption/replanning. For unknown dispatch maintain existing fail-closed readback; persist/recover original child job IDs from the owner. Confirm retention exact-head and occupied-name refusal, no approval creation, both directions, native provider rejection and post-merge tree drift. Verified pair state is not evidence that the caller itself caused an independently completed write.

## 3. Stack publication (AC7–AC9)

Read `stack_model.py`, `stack_prepare.py`, `stack_proof.py`, `stack_pair_plan.py`, `stack_pairs.py`, `stack_publish.py` and `stack_publish_run.py`. The explicit publication intent now exists (not sync-pair force, not shell instructions); every pair must supply github_remote and delivery with empty pair authorization. Validate it through the real adapter and complete the remaining acceptance below. Before any external write prove artifact ownership, clean worktree, exact selected ref/old head/new head/parent/delta and route binding, and reject foreign paths or stale/ambiguous state. Extend the existing delivery owner on Lenovo, not a new bridge/transport: allow a verified rewritten-history artifact under an explicit per-ref expected-old lease and signed request, preserving normal fast-forward delivery restrictions. Transfer only required verified objects through existing owned staging; no arbitrary commands. Prove real bare-remote exact lease acceptance/refusal offline. Confirm private destination, target SHA and fresh expected source on both providers immediately before writes; never blind force or ref reset/delete.

Persist parent operation and deterministic child IDs per layer/provider before dispatch, including artifact and plan digests, auth, old/new heads and expected parent (after previous layer readback). Resolve both provider effects for one layer before the next; read both PR/MR refs and prove actual parent/delta/tree. Journal definitive success, definitive refusal and unknown separately. On partial/unknown, reconcile original job and exact refs (neither, one or both applied, unexpected head), continue only proven unattempted steps, stop on conflict. No auto-rollback by force. Include fixture for partial publication interrupted after provider A succeeds, provider B loses response, and stale child; assert exact mutation sequence and that completed writes never repeat. No external mutation while publication_ready is false.

## 4. Remediation (AC10–AC13)

Do not add cross-platform discussion sync. Existing strict retry/readback stays. Automatic resolve must be conditional on the exact reviewed discussion/version (including replies and resolved state) with verified complete evidence, approved MR/head and gate. Verify native/versioned atomic behavior in an authorized disposable MR; without proof retain current no-write refusal and AC10 open. Request explicit review of a manual resolution alternative rather than calling ordinary resolve after a GET. Recheck approval/head/pipeline drift, retry only eligible failed jobs, bounded attempts, verified readiness only after full post-action readback.

## 5. Legacy discovery inventory and ownership (AC14–AC16)

Static inventory at this PR's base/head; installed host catalog remains unobserved. Keep unique routes until parity, including internal drivers and programmatic callers.

| Old discovery / references | Canonical route for overlapping intent | Unique or retained scope |
| --- | --- | --- |
| `mirror-mr`, AGENTS mirror entry, `skills/mirror-mr/SKILL.md`, `docs/mirror-mr.md`, `scripts/mirror_mr/mirror_mr.py` | `t-git compare`, `deliver`, `sync-pair`, `merge-pair` | First import/mirror supplied open or merged MR into private GitHub; keep until explicit parity |
| `dell-lan-local-dev`, AGENTS local/host checkout entry, `skills/dell-lan-local-dev/SKILL.md`, `docs/fresh-base.md`, `docs/first-import.md` | `t-git deliver`, `deps-restore`; `t-gitlab apply-commit`, `create-mr`, `set-draft` | Full first checkout, base/transfer/publish-existing, host-specific preparation; keep missing sub-intents |
| Legacy pipeline observer `docs/pipeline-observer.md`, `scripts/pipeline_observer/probe.py` | `t-gitlab pipeline-verify` | Existing programmatic caller using same strict gate; do not remove driver |
| `lan-task-bridge`, `docs/lan-bridge.md`, `scripts/lan_bridge/` | `t-lan` for generic jobs, pipelines, recovery, diagnostics | Raw signed route for dedicated Lenovo Jira/DCO flows; keep |
| `t-git`, `t-gitlab`, `t-lan`, `t-jira` | Themselves | Canonical; no retirement |
| `release`, `two-host-rollout`, `create-dco-feature-flags-protocol` | Themselves | Unrelated release/rollout/protocol intents; retain |

Installer `skills/release/scripts/install.ps1` discovers pinned skill files, with exact owned junction/copy handling; examine its existing migration/rollback contract. `scripts/two_host_rollout/skills-assess.mjs`, `apply-host.mjs`, and the two-host rollout docs are the existing rollout owners; Jira-specific migration does not establish general Git parity. On both hosts enumerate exact installed links/copies and ownership evidence, run old/new parity matrix for each sub-intent, and update AGENTS, skill pointers, docs and installer/rollout selection only for proven duplicates. Preview exact old→new actions; reject foreign/user-modified entries; preserve recovery information and rollback, verify launcher discovery from unrelated cwd; repeat idempotently. Do not delete arbitrary user skills or modify t-lan/Jira routes. Actual rollout requires separate manager authorization.

## Verification to run before merge

In an authorized full checkout, use the actual PR base and head. This environment could not resolve github.com from the container (git ls-remote exit 128); only the GitHub connector was available for source and commits. Do not attempt alternate credential/network routes. Local isolated copies were hash-verified and 23 focused tests passed: 5 history, 9 native completion, 5 linked-stack plan, 4 artifact proofs. This is not a full checkout test run. New consumer evals and paired guard tests are supplied but have not been executed here. The old PR description's earlier unsubstantiated test claim is superseded by this actual run.

```sh
python scripts/affected_tests.py --base <BASE_SHA> --head <PR_HEAD_SHA> --dry-run --json
python scripts/affected_tests.py --base <BASE_SHA> --head <PR_HEAD_SHA>
python scripts/t-git.py eval
python scripts/t-gitlab.py eval
```

Record the exact selected files/suites and exits, inspect import-graph selection for new modules/tests and fix only real dependency omissions/false expansion; do not run the whole project by default. Run applicable token guard and lint-staged per AGENTS and test-design. Exercise root/per-command JSON help, workflows and real CLI parser, invalid configs, unrelated cwd, one JSON stdout, redacted logs, native non-paired merge unchanged. Agent evals must compare common baseline/current scenario IDs (not aggregate metrics from unlike sets), count intent completion, provider/CLI calls, manual inputs and recovery; add remaining stack publish and metadata journeys once implemented. Independent review must evaluate all 13 agent-first practices and four mechanism groups, with evidence, not a declaration of conformance. Keep issue open until the agreed full matrix passes; live acceptance/rollout is manager-owned.
