# Jira protocol agent skill (`t-jira`)

`skills/t-jira/SKILL.md` (`t-jira`) is the sole repository Jira agent skill, installed alone on Lenovo around `scripts/t-jira.mjs` (`docs/t-jira.md`).

Run the same `t-jira` CLI on Lenovo when a task starts on Dell. The
[signed LAN bridge](lenovo-hosted-scripts.md) handles transport.

## Installation (sole `t-jira` on Lenovo)

Install `t-jira` from a checkout holding `skills/t-jira/SKILL.md`, `skills/t-jira/scripts/resolve.ps1`, `scripts/t-jira*.mjs`, and `scripts/jira_protocol/`:

```powershell
node scripts/install-cli-jira-skills.mjs `
  --target-root $env:USERPROFILE\.agents\skills
```

- Installs only `<target-root>\t-jira` (no `cli-*` directories).
- Writes `runtime-manifest.json` with schema `t-jira-install/1` and SHA-256 digests for `SKILL.md`, `scripts/resolve.ps1`, `scripts/t-jira*.mjs`, and `scripts/jira_protocol/*.mjs`.
- Re-running against an unchanged managed destination succeeds (`{ installed: [], unchanged: [...] }`). Any unknown directory, non-directory, extra file, or modified payload refuses without overwriting.
- Existing `cli-*` profile migration: `--preview` / `--dry-run` classifies the 10 legacy `cli-*` names read-only without mutating discovery or source checkouts. On apply, only proven installer-owned entries (junctions pointing to `<legacy-checkout>/skills/<name>` with legacy revision evidence, or `cli-jira-skill-runtime/1` copies whose manifest, payload hashes, `SKILL.md`, and optional `agents/openai.yaml` match trusted historical/revision entries with no extra files or links) are rechecked at mutation point and moved reversibly outside `<target-root>` (default sibling `.t-jira-retired-legacy/<run>` or `--retire-dir <dir>`), rolling back if `t-jira` install fails. Unproven, foreign, or user-modified entries stay untouched and are reported. Flags: `--legacy-checkout <dir>`, `--legacy-revision <rev>`, `--no-retire-legacy`.
- Passing `--runtime-root <checkout>` packages `scripts/t-jira*.mjs` and `scripts/jira_protocol/*.mjs` from another task-runner checkout.
- Production `read-fields` and `search` use the authenticated Spirit Jira profile of the Lenovo worker account. Unmigrated operations (including write planning and recovery) require owner-provisioned `T_JIRA_LEGACY_SESSION_COOKIE` in that worker's environment and same-session `T_JIRA_LEGACY_ATL_TOKEN` for assignment when required. No local credential file is read. Use `NODE_USE_SYSTEM_CA=1`, keep TLS verification enabled, and follow [session inputs](jira-protocol.md#session-inputs). Installation neither obtains nor stores credentials. Failed Spirit reads do not fall back to the legacy executor.

## Command surface and boundaries

Discover current commands and options from the installed CLI:

```powershell
node scripts/t-jira.mjs --help --json
```

All write commands (`comment`, `create-backlog-issue`, `create-subtask`, `ensure`, `transition`, `transition-to-status`, `assign`, `flag`, `edit`) require an `--op-id` and create an offline/read-only plan before `confirm --op-id ... --digest ...`. On interruption, inspect `status --op-id ...` and reconcile read-only/readback via `resume --op-id ...` rather than repeating writes blindly. HTTP 401/403 is terminal. See `docs/t-jira.md` and `docs/jira-protocol.md` for readback, field visibility (`validate` / `read-fields`), chunked output (`read-chunk`), and completeness rules.

`ensure --op-id <id> --issue <LEL-KEY> [--assignee <LOGIN|me>] [--status <ID|NAME>]` idempotently converges assignee and/or status: already-satisfied targets are skipped, a no-op returns `Completed` with `writes: 0`, and `--assignee me` resolves the authenticated login during planning. Confirm verifies final status and resolved assignee readback; on `Unknown`, `resume` with the same op-id continues only unattempted steps and never replays an attempted assignment or transition.

When authoring Jira creation payloads, never include checklist fields or engineering-hour/time-estimate fields (`checklist`, `timeoriginalestimate`, `timeestimate`, engineering hours/effort, `Инженерные часы`, `Оценка трудозатрат`, or matching custom fields) in `--fields` or batch `fields` for `create-subtask` or `create-backlog-issue`; offline normalization and live create metadata reject them before any creation POST. Put checklist notes in `description` instead. If a creation payload includes `assignee`, completion requires the actual readback assignee to match that exact login.
