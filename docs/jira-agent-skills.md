# Jira protocol agent skill (`t-jira`)

`skills/t-jira/SKILL.md` (`t-jira`) is the sole repository Jira agent skill, installed alone on Lenovo around `scripts/t-jira.mjs` (`docs/t-jira.md`).

The previous ten per-operation `cli-*-jira-*` skill entrypoints (`cli-create-lel-service-backlog-issue`, `cli-assign-jira-issue`, `cli-transition-jira-issue`, `cli-transition-jira-status`, `cli-extract-jira-content`, `cli-find-sibling-issues`, `cli-read-selected-fields`, `cli-flag-jira-issue`, `cli-create-jira-subtask`, `cli-create-jira-subtasks`) are retired in this repository. `scripts/jira-protocol.mjs`, `scripts/jira_protocol/`, and `docs/jira-protocol*.md` remain in place for internal modules, the signed-queue route (`docs/lenovo-hosted-scripts.md`), and backward compatibility with older checkouts.

`t-jira` coexists with Personal Agent Toolkit Jira skills and does not replace or silently fall back to `dp jira`, Nessy, browser automation, or an Atlassian connector.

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
- Session inputs come only from `JIRA_SESSION_COOKIE` (plus `JIRA_ATL_TOKEN` for `assign`) with `NODE_USE_SYSTEM_CA=1` and TLS verification enabled (`docs/jira-protocol.md`). Installation neither obtains nor stores credentials.

## Command surface and boundaries

Discover current commands and options from the installed CLI:

```powershell
node scripts/t-jira.mjs --help --json
```

All write commands (`comment`, `create-backlog-issue`, `create-subtask`, `transition`, `transition-to-status`, `assign`, `flag`) require an `--op-id` and create an offline/read-only plan before `confirm --op-id ... --digest ...`. On interruption, inspect `status --op-id ...` and reconcile read-only/readback via `resume --op-id ...` rather than repeating writes blindly. HTTP 401/403 is terminal. See `docs/t-jira.md` and `docs/jira-protocol.md` for readback, field visibility (`validate` / `read-fields`), chunked output (`read-chunk`), and completeness rules.
