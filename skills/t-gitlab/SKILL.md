---
name: t-gitlab
description: Corporate GitLab MR and CI operations from Dell over the signed LAN bridge (`scripts/t-gitlab.py`). Use for MR overview, multi-MR summaries, post-push CI waits, explicit GitLab merge, diff, discussions, replies, resolves, inline comments, GitHub review comment transfer, create-mr, set-draft/ready, close-mr, append-image, approve, rebase, CI job logs, and failed job retries, including Russian requests («сводка по нескольким MR», «дождись CI после push», «смёржи MR», «открой/создай MR», «сделай MR Ready», «убери Draft», «переведи в Draft», «посмотри diff/комментарии/треды», «ответь/зарезолвь тред», «оставь inline-комментарий», «перенеси согласованные комментарии из GitHub в GitLab», «апрувни MR», «сделай rebase MR», «прикрепи картинку в MR», «проверь CI/пайплайн», «посмотри лог джобы», «перезапусти/ретрай упавшую джобу», «закрой MR», «дочитай/продолжи по op-id»).
---

# t-gitlab

From the Dell project checkout, use `apply-commit --url <MR_URL> --commit <LOCAL_COMMIT>` to add one commit to an open MR. Use `--plan` for an offline preview. For an interrupted operation, repeat the same command with the returned `--op-id`.

From the Dell project in cmd.exe, run the installed launcher.

```cmd
"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd" apply-commit --url <URL> --commit <commit>
```

For approvals and merge blockers use `overview --url <MR_URL>`. Read `approval_evidence` and `mergeability` alongside their SHA and reason fields. Overview discussion counts cover only resolvable threads; `discussions` lists resolvable threads by default and offers `--include-non-resolvable` / `--include-system` for raw non-blocking notes.

## Corporate approval route

On `gitlab.tcsbank.ru`, `approve --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>` submits **only** via Lenovo-side Spirit `POST https://devplatform.tcsbank.ru/api/v2/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}/approvals` with JSON `{"kind":"Approval","attributes":{"sha":"<verified full SHA>","user":{"kind":"Reference","resourceKind":"User","identifier":{"name":"id","value":"<dynamic confirmed active DevPlatform UUID>"}}}}`. There is no native GitLab `POST .../approve` and no fallback for **any** host: unsupported hosts are blocked, including for `--plan` and recovery. Identity is verified via GitLab `/user`, then the pinned DevPlatform MR GET matching `User.attributes.preferredUsername`; the UUID must be unique from the last segment of `self` or `attributes.id`, and missing or conflicting UUID blocks before POST (never use another MR fallback or retry POST). The user ID is dynamic, not hardcoded or a GitLab numeric ID. Neither HTTP `201` nor GitLab `approved_by` confirms success: require the separate `devplatform.py` MR GET `lastCommitSha` matching the verified full SHA, `Approval.sha`, the original actor's `preferredUsername` **and** UUID, and a fresh GitLab HEAD recheck. Before POST, persist original actor identity, UUID, and SHA. On uncertain/timeout exit `3`/`5`, use `status --op-id` / `resume --op-id`: read-only recovery verifies the bound original identity and never retries the POST; an already-observed approval reconciles without resubmitting. Full contract, installed launcher examples, and limitations are in [docs/t-gitlab-approvals.md](../../docs/t-gitlab-approvals.md). Nested-group tenant mapping is refused (`devplatform_project_unsupported`); approval requires active Spirit auth on Lenovo; tokens/unprojected responses are never logged; no live operations in worker checks and never touch `!697`.

For Lenovo auto-merge control use one positional action: `auto-merge <enable|disable|status|list|history|exclude|include|sync|unpause>`. Example: `auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --plan` (offline) then repeat without `--plan` and with `--op-id <OP_ID>`; `--target-branch` defaults to `main` on Lenovo. Use `exclude|include --url <MR_URL>`, `history --limit <N>`, `sync`, `disable`, and read `status`/`list`. Off-target MRs are skipped (`target_mismatch`). Changed SHA or resolvable-thread snapshots refresh automatically with one waiting cycle, and legacy `sha_changed`/`threads_changed`/`target_drift` pauses recover on the first eligible tick with unchanged target and no pending write. After manually verifying the MR in GitLab, `auto-merge unpause --url <MR_URL> --op-id <OP_ID>` is the explicit reset for `unexpected_snapshot`, `unexpected_state`, `unexpected_change`, or `unknown_pending`; it clears the pause and any durable pending marker and does not mutate GitLab itself. Dell sends one signed `control(action, params)` call to Lenovo; on an unknown outcome use `status --op-id` / `resume --op-id`, never a duplicate call. Real CLI MR writes take the runtime's per-MR manual lock on Lenovo; there is no separate lock CLI action. See [docs/t-gitlab-auto-merge.md](../../docs/t-gitlab-auto-merge.md) for schedule (five-minute local Windows task requiring the interactive Lenovo user, no webhooks), SHA approval/CI/thread-snapshot rules, observe-only, retention, and recovery.

For offline command lookup use `search --query "<intent>" [--limit <1-50>]` (default 5; local, bilingual EN/RU, no auth/bridge/queue, no `--plan`). Example: `& $py -X utf8 $cli search --query "merge request discussions"`. No match returns `ok` with empty results and help/workflows next actions; invalid input returns `invalid_search_query` / `invalid_search_limit`.

Thin pointer. [docs/t-gitlab.md](../../docs/t-gitlab.md) and `scripts/t-gitlab.py` inside the installed `task-runner` checkout own command schemas, `--plan` applicability, chunking, exit codes, and safety gates; [docs/lan-bridge-config.md](../../docs/lan-bridge-config.md) owns LAN config. Auth (`dp glab api`) stays on Lenovo only.

## Discover CLI and Python from any cwd (PowerShell)

Resolve the installed `t-gitlab` skill link (`scripts/resolve.ps1` sets `$checkout`, `$cli` -> `scripts/t-gitlab.py`, and `$py` without relying on caller cwd or `python` on `PATH`):

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-gitlab') -Force -ErrorAction Stop
$skillDir = if (@($link.Target)[0]) { [string]@($link.Target)[0] } else { $link.FullName }
. (Join-Path $skillDir 'scripts\resolve.ps1')
```

Invoke commands as `& $py -X utf8 $cli <command> ...` (replace logical `t-gitlab` in `workflows`/`next_actions` with `& $py -X utf8 $cli`, or call `scripts\resolve.ps1 <command> ...` directly). Pass absolute `--image-file`, `--body-file`, and `--position-file` paths from caller cwd.

## Russian intent triggers

- «покажи/проверь MR, статус, апрувы, CI, упавшие джобы» -> `overview --url <MR_URL>`
- «сводка по нескольким MR» -> `mr-summary --url <MR_URL_1> --url <MR_URL_2> [--profile-file <PROFILE_JSON>]`
- «дождись CI после push для SHA» -> `ci-wait --url <MR_URL> --expected-sha <SHA> --max-polls <N> --interval-seconds <S>`
- «смёржи MR» -> `merge-mr --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>` directly after identifying the requested head; `--plan` is optional, not an additional approval step.
- «сделай MR Ready / убери Draft / переведи в Draft» -> `set-draft --url <MR_URL> --ready|--draft`
- «открой/создай MR», «обнови заголовок/описание MR», «закрой MR», «добавь/прикрепи картинку в MR», «сделай ребейз/rebase MR» -> `create-mr`, `update-mr --title <TEXT> --description-file <PATH>`, `close-mr`, `append-image`, `rebase`
- «посмотри diff / комментарии / обсуждения / треды» -> `diff`, `discussions [--unresolved] [--include-non-resolvable]`
- «ответь в тред», «резолвь/закрой/открой тред», «inline-комментарий», «апрувни MR» -> `reply`, `resolve`, `comment-line`, `approve`
- «перенеси согласованные комментарии из GitHub PR в GitLab MR» -> `transfer-review --repo <owner/name> --pr <N> --plan`, then after explicit approval `transfer-review --repo <owner/name> --pr <N> --apply` (never auto-apply; `--plan` never posts but still reads live GitLab `/user` and discussions; `--input-file` supports an offline GitHub snapshot `t-gitlab/transfer-review-input/1` and replaces only GitHub reads)
- «лог упавшей джобы», «перезапусти/ретрай упавшую джобу» -> `job-log`, `job-retry`
- «проверь статус / продолжи / дочитай по op-id» -> `status --op-id <OP_ID>`, `resume --op-id <OP_ID>`
- «auto-merge / сними паузу auto-merge» -> `auto-merge` positional actions; after manual GitLab verification, `auto-merge unpause --url <MR_URL> --op-id <OP_ID>` explicitly resets `unexpected_snapshot`, `unexpected_state`, `unexpected_change`, or `unknown_pending` including any pending marker

## Discovery & recovery pointers

- Machine schema & workflows (offline): `& $py -X utf8 $cli --help --json`, `& $py -X utf8 $cli workflows`, `& $py -X utf8 $cli search --query "<intent>" [--limit <1-50>]`, `& $py -X utf8 $cli validate --target-command <cmd> ...`, plus `--plan`/`--dry-run` on read/write commands only. `--plan` itself is not always offline: commands that read live GitLab data (such as `transfer-review`) still need live GitLab reads, and auto/bridge mode still requires bridge config and shared staging (even with `--input-file`).
- Live `--mode auto` fails closed on Dell when bridge config is absent (`bridge_config_missing`, exit `2`). On writes pass `--op-id <OP_ID>`; on exit `3`/`5` inspect `status --op-id <OP_ID>` and recover via `resume --op-id <OP_ID>`. See [docs/t-gitlab.md](../../docs/t-gitlab.md).

## Route boundaries

- Single Ready/Draft toggle -> `set-draft --ready|--draft` after Dell-side history, gate, and description checks; strict SHA + profile gate -> `pipeline-verify --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON>`; legacy `docs/pipeline-observer.md` `probe.py` uses the same strict gate through the t-gitlab transport.
- Single CI overview / job log / job retry -> `overview|job-log|job-retry`; strict SHA + `pipeline-observer-checks/1` verdict -> `pipeline-verify` (legacy [docs/pipeline-observer.md](../../docs/pipeline-observer.md) `probe.py` uses the same gate via t-gitlab transport).
- Several MRs in one read-only call -> `mr-summary` (independent per-MR outcomes, optional strict profile gate); exact post-push SHA wait -> `ci-wait`; explicit merge -> `merge-mr` (GitLab alone enforces native merge policy; no implicit local approval/CI/discussion/mergeability gate). Use `--profile-file` only if the caller explicitly requests a separate CI gate.
- Automated merges and exclusions -> `auto-merge` positional actions (`enable`, `disable`, `status`, `list`, `history`, `exclude`, `include`, `sync`, `unpause`) through the signed Dell-to-Lenovo bridge; `--plan`/`validate` stay offline, writes use `--op-id` recovery without duplicate control calls. `unpause --url <MR_URL> --op-id <OP_ID>` is only an explicit manual-verification reset for `unexpected_snapshot`, `unexpected_state`, `unexpected_change`, and `unknown_pending`, clearing pause state and any pending marker without mutating GitLab. Manual MR locks remain owned by the runtime storage layer and are acquired by real CLI MR writes. See [docs/t-gitlab-auto-merge.md](../../docs/t-gitlab-auto-merge.md).
- Offline intent lookup -> `search --query <INTENT>`; discover schema with `--help --json` / `workflows` / `validate`.
- Dell-to-Lenovo branch transfer / publish -> [docs/dell-lan.md](../../docs/dell-lan.md) or [docs/dell-lan-standalone.md](../../docs/dell-lan-standalone.md); explicit private GitHub mirroring -> [skills/mirror-mr/SKILL.md](../mirror-mr/SKILL.md).
- Approved GitHub PR review comments -> GitLab MR transfer -> `transfer-review --repo <owner/name> --pr <N> --plan|--apply`; apply enforces SHA/line freshness, GitHub-link and agent-service filtering, duplicate prevention, verbatim user edits, readback confirmation, and idempotent retry of only missing comments (exit `5` on partial with retry action). `--plan` never posts but reads live GitLab; `--input-file` replaces only GitHub reads. See [docs/t-gitlab.md](../../docs/t-gitlab.md).

- Branch-only push through the signed Dell transport -> [docs/dell-lan-branch.md](../../docs/dell-lan-branch.md).

## Advisory diagnostics & `update-mr`

- `update-mr --url <MR_URL> [--title <TEXT>] [--description-file <PATH>] --op-id <OP_ID>` updates an open MR's title and/or description and verifies the change via readback.
- `overview`, `set-draft` (both `--ready` and `--draft`), `apply-commit`, `rebase`, `approve`, `resolve`, and `update-mr` return advisory `diagnostics.issues[]` (`code`, `severity`, `evidence`, `next_actions`) and `diagnostics.unknown[]` (`field`, `reason`).
- **Operation success vs readiness (`!706`)**: exit `0` confirms only that the command's own operation and readback succeeded, not that the MR is merge-ready. Follow `diagnostics.issues[].next_actions` for remaining blockers.
- **Safe recovery**: pass `--op-id <OP_ID>` on writes; on exit `3`/`5`, run `status --op-id <OP_ID>` and `resume --op-id <OP_ID>` instead of resubmitting.

## Temporary Routing Exceptions

Protected by default. See [docs/routing.md](../../docs/routing.md) for `routing disable|enable|status` (`--user-authorized`, `enable` + `status` after operation).
