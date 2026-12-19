---
name: t-git
description: Unified agent-first Git delivery over a private GitHub PR (gh on Dell) and a corporate GitLab MR (t-gitlab on Lenovo), plus the signed Dell-to-Lenovo base/transfer/branch and owned npm-cache routes. Use for reconciling a mirrored MR/PR pair read-only, preparing a corporate base, transferring a branch without publishing, publishing a selected branch without creating an MR, and restoring exact npm dependencies offline.
---

# t-git

One consumer entry. `prog` is `scripts/t-git.py` in the installed
`task-runner` checkout. Resolve it and Dell Python from any cwd:

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-git') -Force -ErrorAction Stop
$skillDir = if (@($link.Target)[0]) { [string]@($link.Target)[0] } else { $link.FullName }
. (Join-Path $skillDir 'scripts\resolve.ps1')
& $py -X utf8 $cli --help --json
& $py -X utf8 $cli workflows
```

## Route boundaries

- `compare` is read-only. It pairs the two URLs through the existing
  `mirror-mapping/1` file, reads GitHub with the operator's `gh` context on
  Dell, and reads GitLab by reusing `t-gitlab` on Lenovo. It never matches by
  title and never falls back from one provider to the other.
- `deliver` has explicit intents: `base` prepares the corporate base through
  Lenovo; `transfer` imports a task branch without publishing; `branch`
  imports and pushes the selected branch. It never creates or edits an MR;
  use `t-gitlab create-mr`/`set-draft` separately after a push.
- `deps-restore` consumes the owned npm cache route and proves the lockfile
  with `npm ci --offline` in a disposable copy. `--verify-only` re-proves
  without changing the worktree's `node_modules`.
- `mirror-pr` mirrors one GitHub PR onto the canonical GitLab base and creates
  a verified Draft MR (or Ready with `--ready-if-clean` only after equivalence
  and clean checks). Use `--plan` read-only first, `--squash` to squash, and
  the same `--op-id` to resume unknown outcomes without duplicate pushes/MRs.
  See [docs/t-git-mirror-pr.md](../../docs/t-git-mirror-pr.md).

## Safety rules

- `deliver --intent branch` refuses unless the config's `authorize` contains
  `push`; `--intent transfer` refuses a `push` authorization.
- `compare` classifies evidence as `exact`, `patch-equivalent`, `divergent`,
  or `unavailable`. `unavailable` is exit `3`, never success.
- Unknown job outcomes keep the same job id. Never resubmit a transfer or
  push; read the same id again (`branch_push.py --job-id`, or
  `t-gitlab status/resume --op-id` for MR writes).
- Credentials stay in their host contexts. Configs carry paths, names, and
  SHAs only; the queue key travels through `key_file`.

Thin pointer. `docs/t-git.md` owns schemas, config examples, exit codes, and
recovery. `docs/dell-lan.md`, `docs/dell-lan-standalone.md`,
`docs/dell-lan-branch.md`, and `docs/dell-lan-dependencies.md` own the
underlying route contracts.
