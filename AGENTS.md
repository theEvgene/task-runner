# task-runner

Agent tooling plus the owned runtime: `scripts/` (signed LAN bridge,
Dell/ Lenovo LAN drivers, Jira/GitLab protocol CLIs, installer helpers),
`tests/` (fast offline fixtures per area), and installable `skills/`.

## Lenovo operations

For Lenovo (t-lan, t-worker), ban all persistence: registry writes, scheduled task creation, service installs, autostart, and `cmd.exe /c` log redirection to `%TEMP%`, including diagnostics, deployment, recovery, and one-offs. Restart only manually: Stop Worker then Start Worker.

## Agent entry

Externally invoked agents start here explicitly; this repo assumes no global auto-discovery. Use only the script your intent needs:

- Start a normal Dell/Lenovo operator run (prerequisites, one command or shortcut, visible success, one failure action) -> `docs/start-here.md` (technical diagnosis stays in `docs/runbook.md`).
- Diagnose a worker, queue, SMB, or resumed-thread problem before any repair (one table: case, trusted receipt field, read-only action, stop/readback) -> `docs/runbook.md`.
- Corporate GitLab MR & CI operations from Dell via signed Lenovo bridge (single `set-draft`, MR review/edit/`update-mr`/rebase/approve, single CI `overview`/`job-log`/`job-retry` with diagnostics; schemas in CLI `--help --json`) -> `skills/t-gitlab/SKILL.md` + `docs/t-gitlab.md` **FIRST** (before generic LAN/MR/CI routes; `--mode auto` fails closed without LAN config; `dp glab` stays on Lenovo).
- Lenovo auto-merge control workflow (positional actions, offline plan, op-id recovery) and named signed bridge target selection -> `docs/t-gitlab-auto-merge.md` and `docs/t-gitlab-bridge-targets.md`.
- Strict current-SHA + required-check-profile pipeline verdict (`pipeline-observer-checks/1`) via `t-gitlab pipeline-verify` on Lenovo (read-only; legacy `scripts/pipeline_observer/probe.py` in `docs/pipeline-observer.md` uses the same strict gate through the t-gitlab transport, no gitlab-mr-flow client).
- Mark a prepared MR Ready/convert it back to Draft after history, gate, and description checks pass on Dell -> `t-gitlab set-draft --ready|--draft` (history and MR contents are prepared on Dell; no separate Ready runner).
- Verify the target base and create a task worktree -> `docs/fresh-base.md`.
- Roll out one published revision to Dell and Lenovo and verify both hosts -> `docs/two-host-rollout.md` (separate authorization required for any live run).
- Use raw signed queue transport when a dedicated flow requires it -> `docs/lan-bridge.md`.
- Run generic signed short jobs and caller-owned pipelines, diagnose queues, recover original IDs, or verify workers -> `skills/t-lan/SKILL.md` + `docs/t-lan.md` (`--help --json`, `workflows`; Jira stays `t-jira`, Git/GitLab stays `t-git`/`t-gitlab`).
- Corporate Jira reads, writes, and recovery -> `skills/t-jira/SKILL.md` + `docs/t-jira.md`. Use the installed `t-jira` launcher from Dell via the signed queue or directly on Lenovo. For managed HTTP login, optional local TOTP binding and recovery -> `docs/t-jira-auth.md`.
- Temporarily disable, enable, or check the routing guard for an exact `gitlab` or `jira` command (default protected, `--minutes` default 10, `--user-authorized` required for `disable`, `--help --json`, `T_ROUTING_STATE_DIR` for fixtures) -> `scripts/routing_guard.py` (`routing disable|enable|status`).
- Run Lenovo-hosted DCO scripts or diagnose raw Jira queue results -> `docs/lenovo-hosted-scripts.md` (`lan_bridge` submit/fetch/observe; credentials and DCO state stay on Lenovo).
- Mute or read the default Windows playback mute state on Lenovo through the signed queue -> `docs/lenovo-audio.md`.
- Read one Jira epic batch (epic, subtasks, linked MR OpenAPI/DTO diffs) through one signed Lenovo job with same-`job_id` resume -> `docs/epic-read.md` + `scripts/epic_read.py`.
- Diagnose a generic stuck/failed signed LAN queue job -> `skills/t-lan/SKILL.md`; raw transport diagnosis remains in `docs/lan-queue-diagnosis.md`.
- Admit an explicit managed-write footprint or a shared `capacity:<name>` quota (reservation referee, queue-local quota file, release proof) -> `docs/queue-reservations.md`.
- Check readiness for one selected Dell-to-Lenovo scenario -> `docs/readiness.md` + `scripts/readiness/check.py`.
- Run exactly one bounded host-bound check (Dell local or consented Lenovo) with a real exit and one receipt -> `docs/selected-check.md` + `scripts/readiness/selected.py`.
- Start or force-stop the explicitly configured Lenovo queue set (one or two independent queues; verified owned process trees only) -> `docs/lenovo-worker-operator.md` (`Start-Worker.bat` / `Stop-Worker.bat`). Legacy single-queue launch -> `docs/lenovo-worker-shortcut.md`.
- Install the three Lenovo Desktop Worker shortcuts or inspect the verified latest-rollout restart handoff -> `docs/lenovo-worker-desktop.md` (`scripts/lenovo_worker/desktop_worker.py`).
- Watch one or both Lenovo signed queues and role health in a read-only live table (no stop/restart/retry) -> `scripts/lenovo_worker/Queue-Status.bat` (legacy `scripts/lenovo_worker/Show-Queue.bat`) + `docs/lenovo-queue-screen.md`.
- Recover one retained owned/unknown Lenovo job with an evidence-gated Windows exe (dry-run, then canonical-worker settle, no queue mutation except via the worker) -> `docs/lenovo-job-recovery.md`.
- Import the first verified copy of a remote branch with no Lenovo checkout -> `docs/first-import.md`.
- Compare a linked GitHub PR and GitLab MR, prepare the corporate base, deliver a branch, or restore Lenovo npm dependencies on Dell -> `skills/t-git/SKILL.md` + `docs/t-git.md`.
- Run the full Dell-to-Lenovo dev loop (base, local work, publish, readback) -> `docs/dell-lan.md`.
- Transfer one branch to Lenovo without publication, or publish a branch that already exists there -> `docs/dell-lan-standalone.md` (drivers `lenovo_transfer.py`, `lenovo_publish_existing.py`; combined `publish` route in `docs/dell-lan.md` unchanged).
- Release on Lenovo through the signed queue (bare preview; versioned tag only with explicit version plus explicit confirmation) -> `docs/release.md` + `scripts/release/request.py` (single canonical release entry; `docs/release-tag-preview.md` stays in the tree as legacy and is not an entry).
- Install this repository's skill links (managed junctions under `~/.agents/skills`, never overwriting foreign entries) -> `skills/release/SKILL.md` + `skills/release/scripts/install.ps1` (PAT-owned links migrate only with explicit opt-in and exact ownership proof).
- Open a supplied GitLab MR in private GitHub from a natural-language request -> `skills/mirror-mr/SKILL.md` + `scripts/mirror_mr/mirror_mr.py` (single entry for open/merged mirroring; details `docs/mirror-mr.md`).
- Configure Dell Node isolation (mise), worktree
  `node_modules` cache junctions (setup-worktree-deps.ps1), and Playwright port 8098 origin checks (check-playwright-port.ps1) -> `docs/dell-node-worktree-env.md`.

Corporate routing and the signed queue apply where those docs state them. Do not pass secrets through task scripts, and rely only on guarantees those docs state.

## Agent skills

### Issue tracker

For GitHub on Dell, use the official `gh` skill and the project rules in `docs/agents/issue-tracker.md`.

### Triage labels

Default five canonical triage roles, label string equal to role name. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout: root `GLOSSARY.md` + `docs/adr/`. See `docs/agents/domain.md`.

### Test design

Use contract tests at the cheapest proving level. Run only affected tests
through final checks. For test changes, preview selection separately for a
related non-test input alone (test included) and an unrelated input alone
(test excluded). Both previews are mandatory for added, renamed and modified
tests. Register dynamic dependencies explicitly in `RUNTIME_INPUTS`.
Pre-commit checks staged selection without running tests.
Run a full suite or collect coverage only on explicit user request.
See `docs/agents/test-design.md`.

### File token guard

One file must not exceed ~5,500 tokens (staged guard in pre-commit). See `docs/agents/file-token-guard.md`.

### Release

Standalone-installable `release` skill (preview-first Lenovo release pointer, managed junctions, opt-in old-link migration). See `skills/release/SKILL.md`.

### Corporate GitLab MR & CI

Thin pointer for corporate GitLab MR & CI workflows (`scripts/t-gitlab.py`, portable discovery via `skills/t-gitlab/scripts/resolve.ps1`, `--op-id` recovery). Route here before generic LAN or specialized prep/observer/mirror flows. See `skills/t-gitlab/SKILL.md`.

### LAN operations

Run `scripts/t-lan.py` for generic signed jobs, pipelines, recovery, and queue diagnostics. See `skills/t-lan/SKILL.md` and `docs/t-lan.md`.
Repository-owned pointers for the canonical Dell development and signed bridge
flows live in `skills/dell-lan-local-dev/SKILL.md` and
`skills/lan-task-bridge/SKILL.md`.

### Mirror MR

Natural-language trigger for one supplied GitLab MR URL (open or merged).
See `skills/mirror-mr/SKILL.md`.

### Corporate Jira

Use `skills/t-jira/scripts/resolve.ps1` to discover `scripts/t-jira.mjs`. For writes, plan and confirm. Recover with `status` or `resume` using the original operation ID.
