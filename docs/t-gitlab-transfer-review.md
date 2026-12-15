# Transfer approved GitHub review comments to GitLab (`transfer-review`)

Plan first, then apply after explicit approval:

```powershell
& $py -X utf8 $cli transfer-review --repo <owner/name> --pr <N> --plan
& $py -X utf8 $cli transfer-review --repo <owner/name> --pr <N> --apply
```

`--plan` prints a Markdown table (`Комментарий | Твой ответ | Действие`) plus JSON `rows`, `table`, `summary`, `counts`, `report` and `next_actions`. It never posts. Actions and labels:

| Action                 | Label                         |
| ---------------------- | ----------------------------- |
| `transfer_verbatim`    | `Перенести дословно`          |
| `rewrite_and_transfer` | `Исправить и перенести`       |
| `exclude`              | `Исключить`                   |
| `leave_pending`        | `Оставить на рассмотрении`    |
| `already_published`    | `Уже опубликован, пропустить` |

Live mode requires an explicit GitHub repository. Dell reads the PR and comments via `gh` and stages the snapshot for the signed Lenovo job. Only non-bot replies from the PR author count as decisions. Comments must reference the current head and a current RIGHT-side line. Unless you pass `--url`, the PR body must contain exactly one standalone `Mirror of <MR_URL>` line. Other links are ignored. Missing, malformed or multiple markers block both plan and apply.

For offline testing, pass `--input-file <PATH>` with a `t-gitlab/transfer-review-input/1` JSON snapshot:

```json
{
  "schema": "t-gitlab/transfer-review-input/1",
  "pr": 27,
  "mr_url": "https://gitlab.example/org/app/-/merge_requests/27",
  "expected_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "comments": [
    {
      "id": "C1",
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

Optional overrides: `--url <MR_URL>` and `--expected-sha <SHA>` (apply requires an expected SHA from flags or snapshot). Comments may use `new_path`/`line`, `user_response`/`reply`, and `service_message` aliases.

Mandatory `--apply` gates (fail closed before any write):

- Re-reads GitLab MR head SHA and `diff_refs`, complete diff pagination, and verifies the MR does not move while reading; any SHA mismatch (including per-comment reviewed SHA) returns `transfer_review_sha_drift`.
- Re-validates every approved comment's path/new-side line in the current diff and optional `line_text`; failures return `transfer_review_line_drift`.
- Scans existing GitLab discussions before writes and on retry. Matching non-system notes (exact body + path/line) are `already_published` and skipped, preventing duplicates and enabling idempotent retries.
- Rejects approved comments containing raw GitHub URLs or hidden Markdown links (`github.com`, `githubusercontent.com`, `github.io`), agent service messages/boilerplate, or empty text (`transfer_review_rejected`, exit `1`).
- Preserves user text and edits verbatim (including leading/trailing whitespace/newlines), posts through `comment-line`, and confirms each note by discussion readback plus a final discussions scan.
- Only transfer/rewrite comments are posted; `exclude`, `leave_pending`, and `already_published` are never written.

After apply, the summary report contains:

```text
Согласовано       <approved transfer-intent count>
Опубликовано      <confirmed present in GitLab>
Подтверждено      <confirmed via readback>
Ожидают повтора   <agreed minus confirmed>
Дубликатов        <extra duplicate matches>
```

JSON exposes the same numbers under `summary` (Russian keys) and `counts` (`agreed`, `published`, `confirmed`, `pending_retry`, `duplicates`), plus `rows`, `report`, `posted_this_run` and `readback_verified`. A partial publication stops on the first send error, returns exit `5` with `partial: true`, `error.code: "transfer_review_partial"`, full summary/rows, and a retry `next_action`. Re-running the same `--apply` reads GitLab first and posts only missing comments, producing zero duplicates. Full success returns exit `0`.
