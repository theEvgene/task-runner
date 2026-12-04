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
`4` remote state conflict, `6` incomplete provider evidence.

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
match anything.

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

Patch digests are computed locally per side: paths and hunk content are kept,
provider headers and hunk line numbers are dropped, so a rebase that only
moves lines stays equivalent. Commit `count` and `order` come from the GitHub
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
      "task_worktree": "C:/work/task",
      "task_branch": "feature/example"
    }
  }
  ```

  The result carries `baseSha` from the verified import and the managed
  submit `reservation` proof, plus each stage's receipt path. When
  `task_worktree` and `task_branch` are present, the proven base is checked
  out there with `git worktree add` and the result names that worktree and
  `baseSha`. Set `"import_after": false` to stop after submission.

- **`transfer`** — stages the selected tip, submits one import, and returns a
  readback. `authorize` must contain `import` and must not contain `push`.
  The result says `transferOnly: true`, `published: false`, and has no MR
  identity.

- **`branch`** — writes a branch-only config for the existing
  `branch_push.py` driver, imports and pushes the exact selected SHA, and
  returns `outcome: published` with the observed remote SHA. It requires
  `push` in `authorize`. MR creation is deliberately separate:
  `t-gitlab create-mr`/`set-draft` after the push. Pass `job_id` or
  `reconcile` in the config to resume/observe an existing job; never
  resubmit an unknown one.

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
with `npm ci --offline` plus the project tests in a disposable copy.
`offlineProof` is true only when that run exited `0`.

- `attach.cache_root` attaches the restored cache to the worktree through
  `scripts/dell_env/setup-worktree-deps.ps1 -OfflineOnly`. It is exact-lock
  only: no fallback profile and no online install are accepted.
- `--verify-only` skips the fill and re-proves the worktree lockfile with
  `npm ci --offline` in a disposable directory (`worktreeTouched: false`).

The worktree `.npmrc` is never copied into the offline staging directory, so
registry credentials are not transported with the cache. A cache miss is a
refusal: warm the Lenovo cache with the approved corporate npm workflow, or
use `source_dir`, instead of weakening the proof.

## 4. Measure agent ergonomics (`eval`)

```powershell
& $py -X utf8 $cli eval --metrics-out C:\private\t-git-metrics.jsonl
& $py -X utf8 $cli eval --baseline C:\private\prior.json --metrics-out C:\private\t-git-metrics.jsonl
```

Offline and on demand, never in CI or a default test loop. It replays four
scenarios from fresh temporary state (exact reconcile, divergent reconcile,
dependency plan with zero driver calls, and an unauthorized-push refusal),
then reports `succeeded`, `calls`, `successRate`, `controlledErrors`, and
`recovery`. `--baseline` compares against a prior metrics object or JSONL and
flags `success-rate-dropped` or `call-count-increased`. Token and
intervention telemetry is not available here and is not invented.

## Recovery

- `compare` exit `3`: add `--repo <local-mirror>` or authenticate the missing
  side; do not treat missing evidence as equality.
- `deliver` `branch` unknown: keep the printed job id and rerun the same
  config with `job_id`; after a terminal unknown add `reconcile` and keep the
  original job. Never push a duplicate.
- `deliver` `base`/`transfer` unknown or refused: the stage's receipt and the
  driver JSON are in the result; reconcile the same job id before a new
  submission.
- `deps-restore` `unknown` (exit `3`): reconcile the signed job; `ready`
  requires the disposable `npm ci --offline` and test exit `0`.
- MR writes: `t-gitlab status --op-id <id>` then `resume --op-id <id>`.
  `t-git` never performs an MR write.

## Boundaries

- No second transport, queue, MAC scheme, or credential store.
- No event-driven sync, cross-provider merge, or discussion mirroring in this
  entry.
- Repository pairing is configuration, never a title or commit-subject match.
- A fixture result is never live evidence; `provenance` is recorded as given.
