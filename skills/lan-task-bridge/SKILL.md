---
name: lan-task-bridge
description: Raw signed LAN transport for dedicated task-runner flows, including Lenovo-hosted Jira and DCO scripts. For generic short jobs, pipelines, queue diagnostics, original-ID recovery, and worker verification use t-lan.
---

# LAN task bridge

Before a live operation, follow `docs/lan-bridge-config.md` in the installed
task-runner checkout. Both LAN skills use the same
`%USERPROFILE%\.config\task-runner\lan-bridge.json` settings. The instruction
covers discovery, missing components, and managed Jira reads.

For supported corporate GitLab MR and CI operations (single `set-draft`
Ready/Draft toggle, CI `overview`/`job-log`/`job-retry`, `diff`, `discussions`,
`reply`, `resolve`, `comment-line`, `create-mr`, `close-mr`, `append-image`,
`approve`, `rebase`, `pipeline-verify`), route **first** to `skills/t-gitlab/SKILL.md`
(`docs/t-gitlab.md` + `scripts/t-gitlab.py`) rather than building generic
`lan_bridge.py` commands. Keep specialized `docs/pipeline-observer.md`
(strict SHA+profile verdict via the same t-gitlab gate) and
`skills/mirror-mr/SKILL.md` (GitHub mirroring) on their dedicated routes.

For generic short jobs, caller-owned pipelines, queue diagnostics, original-ID recovery, and worker verification, use `skills/t-lan/SKILL.md` and `docs/t-lan.md`. Raw transport remains available for dedicated flows. Follow the selected raw-transport scenario and `docs/lan-bridge.md` using
`scripts/lan_bridge/lan_bridge.py`. Submit its exact command file, then
observe the SAME JOBID every 30 s for 10 minutes until a MAC-verified
result bound to that id or a concrete blocker arrives
(`docs/lan-bridge.md` "Observation rule"); accept only a MAC-verified
result bound to that id. A short-timeout expiry is unknown, never
completion; never publish a new JOBID WHILE the outcome is unknown. A
MAC-verified terminal worker timeout, truncation, or failure does not prove the application outcome. Fetch the original job and inspect authenticated output. Before further writes, reconcile uncertain Jira operations on Lenovo using status and, when needed, resume with the original op-id from the invocation or signed request; see `docs/lenovo-hosted-scripts.md`. For proven repeatable operations, tune worker limits or output budget before retrying.
After
10 minutes with no response report no response, keeping a confirmed
worker/caller error apart from queue unavailability.

For a stuck or failed raw-transport job, diagnose via `docs/lan-queue-diagnosis.md`
(same id every 30 s for 10 min; timeout is unknown, never a resubmit).

Run corporate Jira commands with `t-jira` on Lenovo. Use
`docs/lenovo-hosted-scripts.md` for the signed submit, fetch, and recovery
sequence. Resolve the queue settings in `docs/lan-bridge-config.md`. Any task-runner checkout path used by another
route is that route's own per-run `--lenovo-checkout` flag: the verified
Lenovo clone is `Documents\repositories\task-runner` under the Lenovo user
profile (resolve on Lenovo with
`Join-Path ([Environment]::GetFolderPath('UserProfile')) 'Documents\repositories\task-runner'`,
pass the expanded absolute path per run, never a username or a `%...%` /
`$env:...` placeholder).
