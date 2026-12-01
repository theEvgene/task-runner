# `t-gitlab` — Agent-First GitLab CLI over Signed LAN Bridge

`scripts/t-gitlab.py` provides an intent-oriented GitLab CLI designed for coding agents running on Dell while all corporate GitLab authentication (`dp glab api`) stays isolated on Lenovo behind the existing HMAC-signed LAN bridge (`scripts/lan_bridge/lan_bridge.py`).

## Security & Host Boundaries

- **Auth on Lenovo only**: all GitLab REST calls execute via `dp glab api --hostname <host> --method <METHOD> <relative_path>` with `DP_NO_WARNINGS="true"` and a single proxy-strip retry on `127.0.0.1:9` refusal. Never place tokens or URLs with embedded credentials in Dell CLI inputs or the queue.
- **Fail-closed `--mode auto` on Dell**: default `--mode auto` always targets the signed LAN bridge and refuses live operations on Dell when LAN configuration is missing (`bridge_config_missing`, exit `2` actionable JSON) — never falling back to local `dp glab` even if `T_GITLAB_LOCAL=1` is set. Lenovo worker executions explicitly pass `--mode lenovo-local`; offline `--help`, `--help --json`, `workflows`, `validate`, `eval`, `--plan`/`--dry-run`, `status`, local `read-chunk`, and completed `resume` readback run without bridge config.
- **Transport**: Dell builds one Lenovo argv rendered strictly with `scripts/dell_lan/shell_command.py` (`--dialect powershell`). Multiline/quote-heavy free text (`--body`, `--title`, `--description`) and uploaded images (`--image-file`) are staged onto the owner-provided SMB shared folder (`--shared-dell-dir` -> `--shared-lenovo-dir`), never interpolated inline.
- **No live writes from worker tests**: automated tests and `t-gitlab eval` use offline HTTP/CLI doubles and disposable local queues only. Manager owns live corporate GitLab acceptance on Lenovo against test branches/MRs.

## Agent Discovery & Route Boundaries

- **Installable skill pointer**: agents invoking from any caller cwd resolve `scripts/t-gitlab.py` and Dell Python through `skills/t-gitlab/SKILL.md` (`%USERPROFILE%\.agents\skills\t-gitlab` + `docs/lan-bridge-config.md`).
- **Single Ready vs full prep**: use `t-gitlab set-draft --url <MR_URL> --ready|--draft` for a single Draft/Ready toggle; use `docs/mr-ready.md` (`mr_ready_run.py`) only for full history rewrite checks + current-head pipeline gate + bounded retry + Ready preparation.
- **Single CI status/log/retry vs strict gate verdict**: use `t-gitlab overview`, `job-log`, and `job-retry` for CI checks, failed job logs, and targeted retries; use `docs/pipeline-observer.md` (`probe.py`) strictly for a `pipeline-observer-checks/1` SHA + required-check-profile verdict.
- **Transfer/publish & GitHub mirroring**: use `docs/dell-lan.md` / `docs/dell-lan-standalone.md` for Dell-to-Lenovo branch transfer or publish, and `docs/mirror-mr.md` (`skills/mirror-mr/SKILL.md`) for explicit private GitHub mirroring.

## Core Workflows

1. **Discover & validate offline (Dell)**:
   - `python scripts/t-gitlab.py --help` (human guide + embedded workflow rules)
   - `python scripts/t-gitlab.py --help --json` (derived machine-readable schema for all 20 commands)
   - `python scripts/t-gitlab.py workflows` (structured JSON examples for review, triage, CI, rebase, and recovery)
   - `python scripts/t-gitlab.py validate --target-command reply --url <MR_URL> --discussion-id <ID> --body <TEXT>`
   - Pass `--plan` / `--dry-run` on any command to preview endpoints/actions without mutating GitLab (`close-mr` runs immediately without a mandatory second confirmation).
2. **Triage discussions & reply (`discussions -> reply -> resolve`)**:
   - `t-gitlab discussions --url <MR_URL> --unresolved` (full paginated threads, humans + bots included, system events opt-in via `--include-system`).
   - `t-gitlab reply --url <MR_URL> --discussion-id <ID> --body-file <PATH> --op-id <OP_ID>` (verifies note presence + author via post-write readback).
   - `t-gitlab resolve --url <MR_URL> --discussion-id <ID> --resolved` (or `--unresolve`).
3. **Create / update / rebase MR (`create-mr`, `set-draft`, `append-image`, `rebase`, `close-mr`)**:
   - `create-mr` verifies pushed `--expected-sha`, defaults `--target-branch` to project `default_branch`, enforces `squash=true` and `remove_source_branch=true`, and reports exact `differences` if an open MR already exists.
   - `append-image` uploads via `POST /projects/:id/uploads`, re-reads fresh actual description, appends markdown at the end, and verifies via readback.
   - `rebase` rebases the MR onto the latest commit of its existing target branch (`PUT /merge_requests/:iid/rebase`), preserves source/target branch names, polls async `rebase_in_progress`, verifies target tip ancestry (`merge_base`/`compare`) and observed source head, and detects conflicts/drift without duplicate submissions.
4. **Strict inline comments & approvals (`diff`, `comment-line`, `approve`)**:
   - `diff` pins MR head `sha` + `diff_refs` before and after pagination, checks `/versions` (`overflow`, `without_files`, `timeout`, availability, commit SHA) and `collapsed`/`too_large` files, and attaches compact ready-made `inline_positions` inside chunks only when comprehensive/pinned (never offering stale positions or stale actions).
   - `comment-line` accepts `--position` / `--position-file` (staged automatically over the signed bridge) alongside `--path`/`--new-line`/`--expected-sha`, verifies current MR/`diff_refs`/hunk line (`old_line` forbidden on `+`, exact on context ` `), refuses ambiguity/removal or stale SHAs with both SHAs + `diff` action, and checks readback.
   - `approve` checks active Lenovo account (`GET /user` + `/approvals`) AND `--expected-sha`; if the MR moved, returns both `expected_sha` and `observed_sha` plus a ready `diff` action in `next_actions`.
5. **CI investigation & retry (`overview`, `job-log`, `job-retry`)**:
   - `overview` returns current-SHA pinned pipeline status, compact `discussions` unresolved resolvable count across all pages (`unknown` + exit `6` on incomplete evidence, zero note bodies), and failed job IDs without fetching logs.
   - `job-log` fetches trace separately, verifies `job.commit.id` (failing closed if absent or mismatched), strips ANSI escapes, redacts secrets, and writes chunk files.
   - `job-retry` proves pre-POST that the job is `failed`, not retried, latest attempt for its name, and (when `--url` passed) belongs to the exact requested MR's current pipeline and SHA; verifies returned attempt identity/pipeline/SHA separately from execution outcome and handles ambiguous `resume` conservatively.
6. **Large outputs & crash reconciliation (`read-chunk`, `status`, `resume`)**:
   - `diff`, `discussions`, and `job-log` return compact summaries, `completeness`, and chunk handles (`t-gitlab read-chunk --handle <H> --chunk 1`).
   - On exit `3` or `5` (timeout/interruption), **never resubmit** — run `t-gitlab resume --op-id <OP_ID>` to re-read the same queue job ID or dispatch read-only readback reconciliation on Lenovo without duplicate writes.

## Exit Codes & Standalone Evals

| Exit | Meaning                                                              |
| ---- | -------------------------------------------------------------------- |
| `0`  | Success (read complete or write verified via readback)               |
| `1`  | Terminal mismatch / blocker (SHA drift, bad diff line, auth 401/403) |
| `2`  | Invalid offline input, URL, SHA, baseline, or bridge configuration   |
| `3`  | Bridge wait timeout / unknown worker outcome (`resume --op-id`)      |
| `4`  | GitLab conflict (`409` / `422`)                                      |
| `5`  | Mutation outcome uncertain; readback reconciliation required         |
| `6`  | Incomplete pagination or GitLab diff/server limit hit                |

Run standalone offline agent evals on demand (not part of CI or `test:affected`):

```powershell
python scripts/t-gitlab.py eval --metrics-out <path>/eval-metrics.jsonl --baseline <path>/eval-metrics.jsonl
```
