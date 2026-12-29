# `t-git` — unified Git delivery for agents

`scripts/t-git.py` is one consumer entry over two sides that already exist:

- **Corporate GitLab** is read and written only through `t-gitlab` on Lenovo
  (`dp glab` over the signed LAN bridge).
- **Private GitHub** is read with the operator's `gh` context on Dell.
- **Dell-to-Lenovo delivery** reuses the existing drivers in
  `scripts/dell_lan/` and the owned npm cache route.

`t-git` adds reconciliation and orchestration. It owns no transport, queue
protocol, credential, or merge-request write.

## Discovery

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-git') -Force -ErrorAction Stop
$skillDir = if (@($link.Target)[0]) { [string]@($link.Target)[0] } else { $link.FullName }
. (Join-Path $skillDir 'scripts\resolve.ps1')
& $py -X utf8 $cli --help           # embedded agent guide
& $py -X utf8 $cli --help --json    # machine schema, commands, exit codes
& $py -X utf8 $cli workflows        # multi-step examples
& $py -X utf8 $cli <command> --help --json
```

Every command prints one compact JSON object. Diagnostics and progress are
never mixed into it. Calls are logged as JSONL to
`~/.config/task-runner/logs/t-git.jsonl` (override with `--log-file` or
`T_GIT_LOG_FILE`); token-like values are redacted.

Exit codes: `0` success, `1` blocked/divergent/mismatch, `2` invalid input or
configuration, `3` unknown or unavailable evidence (reconcile before retry),
`4` local or remote state conflict, `6` incomplete provider evidence.

For `retain-source`, `stack-inspect`, `stack-prepare`, `stack-verify`, and
`stack-publish`, see
[source retention and local stack preparation](t-git-lifecycle.md).
These are explicit intents with narrower completion contracts than a full
two-provider merge.

## 1. Reconcile a private GitHub PR and a corporate GitLab MR (`compare`)

```powershell
& $py -X utf8 $cli compare `
  --github-pr https://github.example/owner/app/pull/11 `
  --gitlab-mr https://gitlab.example/group/app/-/merge_requests/22 `
  --mapping-file C:\private\mirror-mapping.json `
  [--repo C:\work\mirror]
```

Read-only. The repository pair is proven by the existing
`mirror-mapping/1` file (`version` plus `mirrors` mapping
`<gitlab-host>/<group/project>` to `owner/repo`). A URL outside that pair is
refused; titles and commit subjects are reported for audit but never used to
match anything. The mapped repository is also read back with `gh repo view`
invoked the same way the mirror route invokes it — `owner/repo` without a host
prefix, so `gh`'s own configured host context resolves it. The repository must
be `private`, and its canonical URL must name the PR's host and the mapped
owner/repo: a PR on another host that truthfully serves the same owner/repo is
refused even when every returned field agrees. A PR URL returned by `gh` that
differs from the requested host/repository/number is refused.

Patch evidence is accepted only when both sides prove the same revision:

- GitHub: `gh pr diff` is read through a byte-faithful protocol, so line
  endings inside added content stay significant; a runner that cannot preserve
  the subprocess bytes marks the patch `unavailable` instead of comparing
  newline-normalized text. `gh pr view` is read before and after the diff; a
  head or base change during the diff read also makes the patch `unavailable`.
- GitLab: `t-gitlab diff` must exit `0` with
  `completeness.comprehensive=true` and `completeness.pinned=true`, complete
  `diff_refs`, and a head SHA matching the overview. Exit `6`, unpinned,
  collapsed, oversized, or partially chunked file evidence is `unavailable`.
  Every `read-chunk` response must carry the real chunk schema (`handle`,
  `kind`, `chunk`, `total_chunks`) and metadata recorded when the diff was
  written (`mr_url`, `sha`, `diff_refs`, `pinned`); a chunk recorded for
  another head, base, or MR is not this revision's evidence and the side is
  `unavailable`.

Output (`t-git-compare/1`) reports for each side:

- canonical identity, `state`, `draft`, `ready`, `sourceRef`, `targetRef`;
- `headSha`, `baseSha` (and GitLab `startSha` when present);
- `ci` with a normalized state (`success`, `failed`, `pending`, `none`,
  `stale`) and failed check/job identifiers;
- `patchEvidence` (`github-diff`, `gitlab-diff`, or `unavailable`+reason).

`equivalence.verdict` distinguishes exactly:

| verdict            | meaning                                                                                       |
| ------------------ | --------------------------------------------------------------------------------------------- |
| `exact`            | head SHAs are identical (base equality is reported separately)                                |
| `patch-equivalent` | heads differ, but independently computed normalized changed content is identical after rebase |
| `divergent`        | both sides produced patch evidence and it differs (exit `1`)                                  |
| `unavailable`      | one side could not prove a head or a patch (exit `3`)                                         |

Patch digests are computed locally per side: paths, changed payload bytes
(including trailing spaces and line endings), significant file mode,
new/deleted/rename markers, and missing-final-newline markers are kept, while
provider headers and hunk line numbers are dropped, so a rebase that only
moves lines stays equivalent. GitLab `chunked_part` file fragments are
reassembled before comparison; an incomplete part set is `unavailable`.
Commit `count` and `order` come from the GitHub
API and, for GitLab, from a local mirror passed as `--repo`. Without `--repo`
the GitLab commit list is explicitly `unavailable` rather than guessed.

Pass a local mirror that holds both heads when commit order matters:
`--repo C:\work\mirror` (the same checkout the mirror route already uses).

## 2. Deliver a base, a transfer, or a branch (`deliver`)

`deliver` takes one UTF-8 JSON config with an explicit `intent`. Use
`--plan` to print the exact driver argv without writing or submitting.

```powershell
& $py -X utf8 $cli deliver --config C:\private\deliver.json --plan
& $py -X utf8 $cli deliver --config C:\private\deliver.json
```

### Common config

```json
{
  "schema": "t-git-deliver-config/1",
  "intent": "branch",
  "worktree": "C:/work/task",
  "anchor_repo": "C:/work/source-copy",
  "branch": "feature/example",
  "target_branch": "team/main",
  "base": "<40-hex target base>",
  "host": "gitlab.example",
  "project": "group/example",
  "shared": "//host/share",
  "queue": "//host/share/queue",
  "key_file": "C:/private/queue.key",
  "key_format": "raw",
  "dialect": "powershell",
  "lenovo_skill_dir": "C:/tools/task-runner",
  "lenovo_driver_dir": "C:/tools/task-runner/scripts/dell_lan",
  "lenovo_python": "C:/tools/Python/python.exe",
  "lenovo_checkout": "C:/work/source",
  "lenovo_worktree": "C:/work/task",
  "receipt_dir": "C:/private/receipts",
  "authorize": ["import", "push"],
  "selection": { "branch": "feature/example" },
  "provenance": "fixture"
}
```

`anchor_repo` is the read-only Dell copy checked out at `base`; `worktree` is
the task worktree at the selected tip and `lenovo_worktree` is the distinct
Lenovo target. `lenovo_driver_dir` defaults to
`<lenovo_skill_dir>/scripts/dell_lan` (the owned driver location).

Selection is exactly one of `commit` (a 40-hex commit that must exist in the
worktree), `range` (`<base>..<tip>`), or `branch` (the checked-out branch
tip). `branch` is the remote source branch name. The worktree must be clean
and checked out on it; the existing branch driver re-verifies this and the
base ancestry.

### Intents

- **`base`** — prepares the corporate base through Lenovo:

  ```json
  {
    "schema": "t-git-deliver-config/1",
    "intent": "base",
    "shared": "//host/share",
    "queue": "//host/share/queue",
    "key_file": "C:/private/queue.key",
    "dialect": "powershell",
    "lenovo_skill_dir": "C:/tools/task-runner",
    "lenovo_python": "C:/tools/Python/python.exe",
    "receipt_dir": "C:/private/receipts",
    "base_prepare": {
      "repo": "C:/work/source",
      "repo_out": "C:/work/source-copy",
      "ref_full": "refs/heads/team/main",
      "lenovo_checkout": "C:/work/source",
      "expected_project": "group/example",
      "target_branch": "team/main",
      "task_worktree": "C:/work/task",
      "task_branch": "feature/example"
    }
  }
  ```

  The base request (`dell-lan-base-request/1`) is not a managed write: it is
  submitted through the standard signed bridge client
  (`scripts/lan_bridge/lan_bridge.py submit`) with the request's
  `expectedCwd` sealed into the job (`--cwd` and `--expected-cwd`) and the
  bundle manifest declared as a return file. The result carries `baseSha`
  from the verified import (`dell_base_import.py` verifies the sealed job and
  its MAC-bound result, the bundle digest, and the manifest) plus each
  stage's receipt path; the base route carries no reservation claim. A
  `fetch_timeout` in the config bounds the import's result wait.

  The import branch name is the exact branch the proven base ref advertises
  (`refs/heads/team/main` is the branch `team/main`, never its last
  segment). A `target_branch` that names a different branch is contradictory
  input and is refused before any ref is written or any job is submitted.
  When `task_worktree` and `task_branch` are present, the proven base is
  checked out there with `git worktree add`, and the verified `baseSha` goes
  only into the exact tracking ref `refs/remotes/origin/<base branch>` (local
  bookkeeping, no remote mutation); the result names that worktree, tracking
  ref, and `baseSha`. That tracking ref is what the branch-only owner
  verifies before staging. Set `"import_after": false` to stop after
  submission.

  The submit prints one `JOBID=<32hex>`. A published job whose verified
  result is not ready (import exit `3`) returns exit `3` with
  `resubmit: forbidden`; rerun the same config with `job_id` and the original
  `token` to resume the import instead of submitting again. A refused submit
  is `base-submit-refused` and writes nothing.

- **`transfer`** — stages the selected tip, submits one import, and returns a
  readback. `authorize` must contain `import` and must not contain `push`.
  `anchor_repo` (the read-only copy at `base`) is required and must differ
  from `worktree`; the Lenovo worktree is passed to the sealed transfer
  result check. The result says `transferOnly: true`, `published: false`, and
  has no MR identity.

- **`branch`** — writes a branch-only config for the existing
  `branch_push.py` driver, imports and pushes the exact selected SHA, and
  returns `outcome: published` with the observed remote SHA. A signed
  publication result bound to another branch or another SHA is refused
  (`branch-binding-mismatch`, exit `1`) without claiming publication and
  without proposing an MR. It requires `push` in `authorize`. MR creation is
  deliberately separate: `t-gitlab create-mr`/`set-draft` after the push.
  Pass `job_id` or `reconcile` in the config to resume/observe an existing
  job; never resubmit an unknown one. A rewritten history (`history:
"rewritten"` with the exact `rewrite` proof and `publish-rewrite` in
  `authorize`) uses the detached prepared artifact and an exact old-head lease
  instead of fast-forward ancestry; normal delivery is unchanged.

## 3. Restore exact npm dependencies (`deps-restore`)

```powershell
& $py -X utf8 $cli deps-restore --config C:\private\deps.json --plan
& $py -X utf8 $cli deps-restore --config C:\private\deps.json
& $py -X utf8 $cli deps-restore --config C:\private\deps.json --verify-only
```

```json
{
  "schema": "t-git-deps-config/1",
  "worktree": "C:/work/task",
  "cache_dir": "C:/private/npm-cache",
  "scratch_root": "C:/private/scratch",
  "receipt": "C:/private/receipts/deps.json",
  "public_registry": "https://registry.npmjs.org",
  "lenovo": {
    "python": "C:/tools/Python/python.exe",
    "driver_dir": "C:/tools/task-runner/scripts/dell_lan",
    "npm_cache": "C:/Users/owner/AppData/Local/npm-cache",
    "shared": "//host/share",
    "shared_lenovo": "//host/share",
    "queue": "//host/share/queue",
    "key_file": "C:/private/queue.key"
  },
  "attach": { "cache_root": "C:/Users/owner/.cache/l-loans-ui-deps" }
}
```

Exactly one Lenovo source is required: `npm_cache` (a cache root containing
`_cacache`, resolved on Lenovo with `npm config get cache`) or
`source_dir` (verified, staged tarballs). The existing
`dell_deps_restore.py` classifies every locked entry, pulls closed packages
in one signed batch, re-verifies each byte against the lock, and finishes
with `npm ci --offline` in a disposable copy. Restore has no changed-file
selection, so the driver reports `ready-tests-skipped` with unknown test
impact by default. Run affected checks separately. Only a direct
`dell_deps_restore.py --run-full-tests` invocation opts into `npm test`
after installation. A failing script returns `tests-failed`. Explicit
`skip_tests: true` still requires `skip_tests_reason`.
`offlineProof` is true only when the receipt written by this invocation
proves `lockUnchanged`, `projectUntouched`, and an `npm ci --offline`
install. `testsVerdict` separately reports whether the optional project
tests ran and their exit code; a skipped or absent test run does not erase
the offline install proof.

- `attach.cache_root` attaches the restored cache to the worktree through
  `scripts/dell_env/setup-worktree-deps.ps1 -OfflineOnly`. It is exact-lock
  only: no fallback profile and no online install are accepted. An existing
  `node_modules` is certified only when it is the exact by-lock junction (or
  its target manifest names this lock SHA); otherwise it is refused with
  `verdict: mismatch` and left untouched.
- `--verify-only` skips the fill and re-proves the worktree lockfile with
  `npm ci --offline` in a disposable directory (`worktreeTouched: false`).

The config's `lockfile` names the lock npm actually selects: only
`package-lock.json` and `npm-shrinkwrap.json` are supported, and the selected
file is forwarded to the provisioner and verified by its own content hash —
in the disposable copy it travels under its own name, so npm's lockfile
precedence selects exactly the proven content. When the worktree contains
both files, `npm ci` would select `npm-shrinkwrap.json`, so a
`package-lock.json` configuration is refused (`lockfile-precedence-conflict`)
before any success; prove the shrinkwrap explicitly or remove it.

The worktree `.npmrc` is never copied into the offline staging directory, so
registry credentials are not transported with the cache. A cache miss is a
refusal: warm the Lenovo cache with the approved corporate npm workflow, or
use `source_dir`, instead of weakening the proof.

## 4. Measure agent ergonomics (`eval`)

```powershell
& $py -X utf8 $cli eval --metrics-out C:\private\t-git-metrics.jsonl
& $py -X utf8 $cli eval --baseline C:\private\prior.json --metrics-out C:\private\t-git-metrics.jsonl
```

Offline and on demand, never in CI or a default test loop. It replays thirteen
scenarios from fresh temporary state under stable IDs: four entry-point
journeys (exact reconcile, divergent reconcile, dependency plan with zero
driver calls, unauthorized-push refusal), four pair journeys (both directions ×
patch-equivalent refusal and interrupted-publication recovery), three native
pair-completion journeys (both directions and a proven pre-submit merge-refusal
recovery), and two stack-publish refusals (unauthorized intent, stale lease).
Each metrics record keeps `succeeded`, `calls`,
`successRate` and `controlledErrors`, plus the per-scenario `results` behind
them.

`recovery` is reported only from scenarios that return an explicit recovery
verdict, together with `recoveryEvidence` (`observed`, `recovered`, `rate`). A
scenario whose name merely contains "recovery" proves nothing — a refusal can
pass without any recovery — so it is not counted. `manualInputs` is recorded
only where a journey actually counts one.

`--baseline` accepts a prior metrics object, a prior `eval` payload, or a JSONL
file (last line) and compares **only the scenario IDs present on both sides**:

- `baseline.coverage` reports the baseline, current and covered scenario counts
  and the `baselineOnly`/`currentOnly` IDs. A scenario missing from one side is
  unmatched, never inferred.
- `baseline.scenarios` lists each covered ID with `ok`, `calls`,
  `cliCalls`, `manualInputs` and `recovered`, each with `available` and
  `delta`. Boolean fields have a null delta.
  A field absent on either side stays `null` (unavailable), which is not an
  observed `0`.
- `baseline.covered` holds the like-for-like aggregates used for
  `success-rate-dropped` and `call-count-increased`. A covered scenario
  with evidence on both sides can flag `manual-inputs-increased`,
  `cli-calls-increased` or `recovery-dropped`.
  The top-level verdict reports the first applicable reason in that order,
  after checking the aggregate success rate and call count.
- `baseline.aggregates` keeps the whole-run summaries as context only. They
  cover different scenario sets as journeys are added, so they never decide a
  regression.

A legacy baseline written before per-scenario results existed is still
accepted: it reports `mode: aggregate-only`, unavailable coverage and no
regression verdict instead of claiming proof from unlike aggregates. Token and
intervention telemetry is not available here and is not invented.

## Recovery

- `compare` exit `3`: add `--repo <local-mirror>` or authenticate the missing
  side; do not treat missing evidence as equality.
- `deliver` `branch` unknown: keep the printed job id and rerun the same
  config with `job_id`; after a terminal unknown add `reconcile` and keep the
  original job. Never push a duplicate.
- `deliver` `base`/`transfer` unknown or refused: the result keeps the printed
  `jobId` and the stage receipts; rerun the same config with `job_id` and the
  original `token` to resume the import/readback. Never submit a second job.
- `deps-restore` `unknown` (exit `3`): reconcile the signed job; `ready`
  requires the bound receipt's disposable `npm ci --offline` proof, and
  `testsVerdict` reports the optional project tests separately.
- MR writes: `t-gitlab status --op-id <id>` then `resume --op-id <id>`.
  `t-git` never performs an MR write.

## Boundaries

- No second transport, queue, MAC scheme, or credential store.
- No event-driven sync, cross-provider merge, or discussion mirroring in this
  entry.
- Repository pairing is configuration, never a title or commit-subject match.
- A fixture result is never live evidence; `provenance` is recorded as given.

## Synchronize the main mirror branch

For an explicitly selected base branch, use [t-git sync-base](t-git-sync-base.md). It uses fresh signed GitLab remote first-export evidence; the ordinary deliver/compare contracts are unchanged.

## Mirror a GitHub PR to a GitLab Draft/Ready MR

Use [t-git mirror-pr](t-git-mirror-pr.md) for one high-level GitHub PR -> GitLab MR mirror with the canonical base model, mandatory fail-closed checks, and idempotent `--op-id` resume.
