# t-jira

Run `scripts/t-jira.mjs` on Lenovo, where credentials, operation state, input files and result chunks are local. This CLI does not transport commands or files between hosts. Use absolute paths for local file arguments. Discover commands with `--help --json` and each command's help; validate selected fields before reading.

Set `NODE_USE_SYSTEM_CA=1` in the Node environment so the corporate CA resolves from the host system store; TLS verification stays enabled (never disable certificate verification or add TLS bypass shims). See `docs/jira-protocol.md` for cookie/session loading rules.

Writes first create an operation plan with an `--op-id`; inspect the plan and confirm its digest. After interruption inspect `status` and use `resume` to reconcile uncertain outcomes rather than repeating a write. Large results can be retrieved through `read-chunk` using the returned identifier and offset. Respect completeness indicators.

`transition-to-status` uses live issue transitions. For an ordered route,
pass comma-separated numeric status IDs to `--via` and a numeric ID to
`--status`. A missing later transition stops the route after its verified
steps. Use `transition --target-column` for a board-column transition.

Run `scripts/t-jira-eval.mjs` explicitly for offline evaluation; its optional output and baseline paths are local. Calls append metadata to `~/.config/task-runner/logs/t-jira.jsonl` by default; `T_JIRA_LOG_FILE` overrides this path. Operation and chunk locations can be overridden with `T_JIRA_STATE_DIR` and `T_JIRA_CHUNK_DIR`.
