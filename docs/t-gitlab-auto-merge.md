# Auto-merge control

Use [t-gitlab](t-gitlab.md) for all agent-facing commands.

`t-gitlab auto-merge <action>` manages the Lenovo auto-merge runtime with one positional action:

- `enable --host <HOST> --project <GROUP/PROJECT> [--target-branch <BRANCH>] [--observe-only] [--resolve-discussions]`
- `disable`, `status`, `list`, `sync`
- `history [--limit <1-500>]`
- `exclude --url <MR_URL>`, `include --url <MR_URL>`

`--observe-only` and `--resolve-discussions` are boolean switches for `enable`; action-inappropriate options fail with a typed error (`unexpected_auto_merge_option`) and invalid actions fail with `invalid_auto_merge_action`. Unknown or missing required options produce clear offline errors before any queue or runtime access.

From Dell, execution uses the existing signed LAN bridge: the validated `control(action, params)` request is sent once to Lenovo, where the runtime executes it. `--plan` / `--dry-run` and `validate --target-command auto-merge ...` run completely offline and return the validated action and parameters without queue publication. Use `--op-id <OP_ID>` on writes; repeating the same request with the same `--op-id` returns the saved result without a duplicate control call, and `status` / `resume --op-id <OP_ID>` recover an interrupted job. A different action/parameter payload with an existing `--op-id` is rejected (`op_id_request_mismatch`).

```powershell
& $py -X utf8 $cli auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --plan
& $py -X utf8 $cli auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --op-id <OP_ID>
& $py -X utf8 $cli auto-merge exclude --url <MR_URL> --op-id <OP_ID>
& $py -X utf8 $cli auto-merge include --url <MR_URL> --op-id <OP_ID>
& $py -X utf8 $cli auto-merge sync --op-id <OP_ID>
& $py -X utf8 $cli auto-merge status --op-id <OP_ID>
& $py -X utf8 $cli auto-merge list
& $py -X utf8 $cli auto-merge history --limit 20
& $py -X utf8 $cli auto-merge disable --op-id <OP_ID>
```

Manual per-MR locks are not implemented by the CLI or bridge; they stay in the storage worker runtime.
