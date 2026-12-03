---
name: dell-lan-local-dev
description: Dell-side development through the task-runner signed LAN queue. Use for the full Dell-to-Lenovo transfer and publish loop, transfer-only, publication of an existing Lenovo branch, readiness checks, or preparing an existing merge request for Ready.
---

# Dell LAN local dev

Thin pointer. This repository owns the drivers and operational contracts; the
skill adds no transport, publication, or Ready logic.

Before a live operation, follow `docs/lan-bridge-config.md` in the installed
task-runner checkout. Both LAN skills use
`%USERPROFILE%\.config\task-runner\lan-bridge.json`.

Choose one canonical route:

- Supported corporate GitLab MR and CI operations (single Ready/Draft toggle
  `set-draft --ready|--draft`, CI `overview`/`job-log`/`job-retry`, `diff`,
  `discussions`, `reply`, `resolve`, `comment-line`, `create-mr`, `close-mr`,
  `append-image`, `approve`, `rebase`): use `skills/t-gitlab/SKILL.md`
  (`docs/t-gitlab.md` + `scripts/t-gitlab.py`) **first** (before generic LAN,
  full Ready prep, or branch transfer/publish).
- Check the selected scenario before a live run: `docs/readiness.md` and
  `scripts/readiness/check.py`.
- Push a branch through Lenovo when the caller will open the MR: use
  `scripts/dell_lan/branch_push.py`. [Branch-only publication](../../docs/dell-lan-branch.md)
  covers the verified remote SHA and recovery by job ID.
- Transfer and branch-only push in one consent-bound run: `docs/dell-lan.md` and
  `scripts/dell_lan/dell_request.py publish` (`--state branch` only; MR steps
  run afterwards via `t-gitlab create-mr`/`set-draft`).
- Transfer without push, or push an already transferred Lenovo
  branch: `docs/dell-lan-standalone.md` and the `transfer` or
  `publish-existing` request subcommand (branch-only; MR via `t-gitlab`).
- Mark a prepared MR Ready with a single toggle
  (after Dell-side history, gate, and description checks):
  `t-gitlab set-draft --url <MR_URL> --ready`.
- Strict SHA + required-check-profile pipeline verdict (read-only):
  `t-gitlab pipeline-verify` (legacy `docs/pipeline-observer.md` `probe.py`
  uses the same gate via t-gitlab transport); explicit private GitHub mirroring:
  `skills/mirror-mr/SKILL.md` (`docs/mirror-mr.md`).
- Generic short jobs, caller-owned pipelines, queue diagnostics, original-ID recovery, and worker verification: `skills/t-lan/SKILL.md`. Raw transport for dedicated flows remains in `docs/lan-bridge.md` and `scripts/lan_bridge/`.

Use paths from the task-runner checkout on both hosts. Keep development,
build, lint, and tests on Dell; use Lenovo only for the corporate and
closed-dependency steps named by the selected route. Each remote read or write
needs the route's explicit authorization. An unknown result is recovered under
the same job id on the same 30 s / 10-minute watch (`docs/lan-bridge.md`
"Observation rule"); WHILE the outcome is unknown it is never permission to
submit a replacement. A MAC-verified terminal worker timeout, truncation, or
failure is a known outcome recovered as a NEW id per that rule.

Run only the fixture suite relevant to a change. The documented tests do not
contact Lenovo, Jira, GitLab, or another network service.

## Lenovo paths for this skill (verified, username-free)

The verified Lenovo task-runner clone is `Documents\repositories\task-runner`
under the Lenovo user profile; no username appears in this repo. Resolve it
on Lenovo with
`Join-Path ([Environment]::GetFolderPath('UserProfile')) 'Documents\repositories\task-runner'`
and pass the expanded absolute path per run through the existing flags of
the selected route (held machine-local by the operator; no new config
field). `first` names no checkout; `base` takes `--lenovo-checkout`
without `--lenovo-worktree`; `publish`/`transfer`/`publish-existing`
take `--lenovo-checkout` plus `--lenovo-worktree` (where the driver
writes); all five take `--lenovo-skill-dir` (plus optional
`--lenovo-driver-dir`, default `<skill-dir>/scripts`) and `--python`.
There is no `--lenovo-flow-dir`/`--flow-dir` and no `--lenovo-client-dir`/
`--client-dir`: retired gitlab-mr-flow wiring fails closed.
Bridge `submit --cwd` is separate per-route worker cwd, not an
alias for `--lenovo-checkout`. Details: `docs/lan-bridge-config.md`.
