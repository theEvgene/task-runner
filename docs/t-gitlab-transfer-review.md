# Transfer approved GitHub review comments to GitLab (`transfer-review`)

Plan first, then apply after explicit approval:

```powershell
& $py -X utf8 $cli transfer-review --repo <owner/name> --pr <N> --plan
& $py -X utf8 $cli transfer-review --repo <owner/name> --pr <N> --apply
```

`--plan` prints a Markdown table (`Комментарий | Твой ответ | Действие`) plus JSON `rows`, `table`, `summary`, `counts`, `report` and `next_actions`. It never posts, but it is not offline: it still performs live GitLab reads (`/user` for the active actor's username + numeric ID and MR discussions for duplicate detection). In `--mode auto` / bridge mode, `--plan` (and `--apply`) also requires signed bridge configuration and a shared staging directory, even when `--input-file` is passed. Actions and labels:

| Action                 | Label                         |
| ---------------------- | ----------------------------- |
| `transfer_verbatim`    | `Перенести дословно`          |
| `rewrite_and_transfer` | `Исправить и перенести`       |
| `exclude`              | `Исключить`                   |
| `leave_pending`        | `Оставить на рассмотрении`    |
| `already_published`    | `Уже опубликован, пропустить` |

Live mode requires an explicit `--repo <owner/name>` (without `--input-file`; missing/invalid repo exits `2`). Dell reads PR metadata and paginated review comments via `gh` for that repository, verifies the PR URL/number belong to it, and rejects duplicate GitHub comment IDs before staging. Dell then writes a normalized snapshot to a content-addressed file (`t-gitlab-staging/t-gitlab-<op_id>-<digest>.json`) in the shared LAN directory and the signed Lenovo job reads that staged snapshot (`input_file_prestaged`); conflicting bytes at the same staged name refuse as `staging_conflict`. Only the latest non-bot reply from the PR author counts as a decision; replies from any other human or bot are ignored. Comments must reference the current PR head (`commit_id == headRefOid`), use the `RIGHT` side, and have a non-null positive `line`; outdated comments with null `line` are refused, never falling back to `original_line`. When `diff_hunk` is present, the line must be a current RIGHT-side added/context hunk line and its `line_text` is derived for later verification. Unless you pass `--url`, the PR body must contain exactly one standalone `Mirror of <MR_URL>` line; other links are ignored. Missing, malformed, or multiple markers block both plan and apply (`transfer_input_invalid`), and PR/snapshot mismatches refuse as `transfer_pr_mismatch`.

For offline testing, pass `--input-file <PATH>` with a `t-gitlab/transfer-review-input/1` JSON snapshot. `--input-file` replaces only the GitHub reads (PR metadata and review comments); GitLab reads (actor identity and discussions), manual MR lock handling on apply, and bridge staging/config requirements in auto mode still apply:

```json
{
  "schema": "t-gitlab/transfer-review-input/1",
  "pr": 27,
  "mr_url": "https://gitlab.example/org/app/-/merge_requests/27",
  "expected_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "comments": [
    {
      "id": "C1",
      "github_id": 123456,
      "body": "Original comment",
      "path": "src/app.py",
      "new_line": 12,
      "line_text": "optional exact new-side line",
      "response": "Согласовано",
      "edited_body": "optional final user text transferred verbatim"
    }
  ]
}
```

Optional overrides: `--url <MR_URL>` and `--expected-sha <SHA>` (apply requires an expected SHA from flags or snapshot; missing returns `transfer_expected_sha_missing`, exit `2`). Both `--plan` and `--apply` duplicate detection requires the active GitLab user's username + numeric ID and the expected MR head SHA; notes by another actor, on a prior revision, or missing identity/revision evidence are never treated as `already_published`. Comments may use `new_path`/`line`, `user_response`/`reply`, and `service_message` aliases. Snapshot comments with `side`/`diff_side` must be `RIGHT`; `commit_id`/`expected_sha` are validated as 40-hex and must match the target MR head during apply. Duplicate comment `id` values (details include `duplicate_ids`) and duplicate `github_id` values are rejected with `transfer_input_invalid` before any GitLab API call, for both `--plan` and `--apply`.

Mandatory `--apply` gates (fail closed before any write):

- Requires `--expected-sha` from flags or snapshot, verifies the active GitLab user's username and numeric ID (`gitlab_user_unconfirmed` if unavailable), and preserves both in receipts/frozen state.
- Before rescan, and again over the exact final send set after rescan, re-reads the MR head SHA and `diff_refs`, requires complete diff pagination, and verifies the MR does not move while reading. Any SHA mismatch (including a per-comment reviewed SHA) returns `transfer_review_sha_drift`; incomplete pagination returns `transfer_review_diff_incomplete`.
- Re-validates every approved comment's path/new-side line in the current diff and fails as `transfer_review_line_drift` if the position moved; when `line_text` is present, the current new-side line text must match exactly.
- Scans existing GitLab discussions before writes and again after a rescan. Matching non-system notes (exact body + path/line, expected MR head revision, and active actor username + ID) are `already_published` and skipped, preventing duplicates and enabling idempotent retries.
- Rejects approved comments containing raw GitHub URLs or hidden Markdown links (`github.com`, `githubusercontent.com`, `github.io`), agent service messages/boilerplate, or empty text (`transfer_review_rejected`, exit `1`); content safety is validated before preflight and again against the rebuilt final send set after rescan.
- Preserves user text and edits verbatim (including leading/trailing whitespace/newlines), posts through `comment-line`, and confirms each note by discussion readback plus a final discussions scan.
- Only transfer/rewrite comments are posted; `exclude`, `leave_pending`, and `already_published` are never written.
- Before the first POST, persists a frozen pre-write record in the operation journal: destination/MR URL, approved rows (`comment`, `action`, `body`, `path`, `new_line`), `expected_sha`, actor username, `actor_id`, and `baseline_complete: true`.
- Sends only the final approved set. On the first send error or unverified result it stops; remaining rows are marked `not_attempted_after_error`. Final readback requires the MR head to remain `expected_sha` (`transfer_review_sha_drift`) and rescans notes, confirming a row only when body, path/new-line, author username + numeric ID, note revision, and note identity all match. Failed confirmations stay pending with `readback_actor_mismatch`, `readback_sha_mismatch`, `readback_missing`, or the final scan error (such as `transfer_review_sha_drift`), or with the failed send error; a later loose match never clears a failed verification.

After apply, the summary report contains:

```text
Согласовано       <approved transfer-intent count>
Опубликовано      <confirmed present in GitLab>
Подтверждено      <confirmed via readback>
Ожидают повтора   <agreed minus confirmed>
Дубликатов        <extra duplicate matches>
```

JSON exposes the same numbers under `summary` (Russian keys) and `counts` (`agreed`, `published`, `confirmed`, `pending_retry`, `duplicates`), plus `rows`, `report`, `posted_this_run` and `readback_verified`. Any partial, unverified, or unknown outcome returns exit `5` (`EXIT_UNKNOWN_MUTATION`) with `ok: false`, `partial: true`, `applied: true`, `error.code: "transfer_review_partial"`, full summary/rows/errors, and a retry `next_action`. Re-running the same `--apply` reads GitLab first and posts only missing comments, producing zero duplicates; full success returns exit `0`.

The partial retry `next_action` always carries the original `--op-id` plus the effective pinned `--url` and `--expected-sha` (including when the initial destination or revision came from a PR marker or snapshot), so a generated retry cannot drift to a marker-named MR or another revision. It preserves the original source mode: `--input-file` retries keep the original file path, verified `--input-sha256` digest, and optional `--repo`; live GitHub retries emit `--repo` only. When a Dell bridge request is reconciled, the retry action is rebuilt from the original Dell inputs and pinned receipt/frozen destination and revision instead of Lenovo staged paths. If the op-id, destination, revision, repo, or input-file digest binding is unavailable, changed, or conflicts with frozen evidence, the action is a read-only `t-gitlab resume --op-id <id>` fallback rather than a potentially misdirected write retry.

`resume --op-id <id>` reconciles against the frozen pre-write rows rather than re-reading the mutable input snapshot, so changed, truncated, or empty `--input-file` content after a partial apply cannot shrink the expected set. It verifies the frozen destination against any requested MR URL (`transfer_review_reconcile_destination_mismatch`), the active actor username + ID against the pre-write actor (`transfer_review_reconcile_actor_mismatch`), and each frozen row's author identity and reviewed MR head SHA (`transfer_review_reconcile_author_mismatch`, `transfer_review_reconcile_revision_mismatch`). Missing frozen confirmations return `transfer_review_reconcile_incomplete`, malformed/duplicate frozen rows return `transfer_review_reconcile_frozen_invalid`, and missing frozen/fallback inputs or expected SHA return `transfer_review_reconcile_missing_input` / `transfer_review_reconcile_sha_missing`; all are exit `5` unknown-mutation results, never a false verified result with zero expected notes.
