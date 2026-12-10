# t-jira

`scripts/t-jira.mjs` is the Jira CLI. It runs directly on Lenovo (credentials,
operation state, input files and chunks local) and is the Dell entry to that
same CLI through the existing signed LAN queue. Dell never receives a Jira
session: it sends one rendered command and reads the authenticated receipt.

Use `--help --json`, per-command help, and `workflows` to discover the current
surface. To validate selected fields before reading an issue, use `validate`; help, `workflows`, and
`validate` are offline and never need auth or bridge settings.

## Modes

| Mode | Where | Behavior |
| --- | --- | --- |
| `lenovo-local` | Lenovo | Default for a direct `node scripts/t-jira.mjs` call. Runs the CLI on this host. |
| `bridge` | Dell | Publishes one signed job that runs `resolve.ps1 ... --mode lenovo-local` on Lenovo, then waits for the verified result. |
| `auto` | either | `lenovo-local` only with `T_JIRA_LOCAL=1` or explicit fixture mode; otherwise require `bridge` (missing configuration is an error). |

The installed launcher (`skills/t-jira/scripts/resolve.ps1`) is the Dell entry:
it selects `--mode bridge` by default, ignoring inherited Jira cookies.
Set `--mode lenovo-local` (or `T_JIRA_MODE=lenovo-local` / `T_JIRA_LOCAL=1`)
only on Lenovo for direct execution. A Lenovo worker invocation already
carries `--mode lenovo-local` from the signed request. All network commands use one HTTP transport against
the pinned `https://jira3.tcsbank.ru` origin. Select the credential source only
on Lenovo with `T_JIRA_HTTP_AUTH`:

| Mode | Authorization |
| --- | --- |
| `bearer` (default) | Existing authenticated DevPlatform profile; `dp auth print-token` supplies the token, not Jira operations. |
| `managed` | Existing owner-approved ID Hub provider and local memory broker; see [managed login](t-jira-auth.md). No dp dependency. |
| `manual` (explicit compatibility) | Owner-provisioned Lenovo session. Never selected from cookie presence. |

There is no fallback or separate reader. Remove retired `T_JIRA_READ_EXECUTOR`
settings (an explicitly selected managed/manual mode may retain `legacy` during
migration). The operator uses `auth-login` and `auth-close` only locally in
managed mode; `auth-check` may use the signed bridge. Help, validation and
local status/cached confirmation do not acquire a session. Each new plan pins
its authorization mode and instance in the confirmation digest. A different
mode, an unbound historical plan or a retired plugin plan cannot confirm or
resume a write. Restore the original mode or reconcile historical status
read-only; never repeat an unknown write. See [session inputs](jira-protocol.md#session-inputs).

## Signed bridge settings

Read `%USERPROFILE%\.config\task-runner\lan-bridge.json` (override path with
`T_JIRA_BRIDGE_CONFIG`; see [shared LAN bridge settings](lan-bridge-config.md)).
Bridge mode requires, with absolute paths:

- `queue_dir`, `key_file`, `key_format` (`raw` or `base64`) — the existing
  signed queue. The key is loaded by the transport helper and is never printed.
- `dell_python` — the absolute Dell interpreter that runs the transport helper.
- `lenovo_jira_working_dir` — the installed t-jira skill directory on Lenovo.
- `jira_instance` — named instance `jira3` or a full bare host such as
  `jira3.tcsbank.ru`, used only to build canonical `https://<host>/browse/<KEY>`
  links. A named instance resolves to its canonical host; an unknown short
  alias is refused rather than turned into a URL.

Optional: `shared_dell_dir` / `shared_lenovo_dir` (file staging and shared
result chunks), `wait_seconds` (600), `poll_seconds` (30),
`status_probe_seconds` (15), `job_timeout_seconds` (300, 1..600), and
`max_output_bytes` (262144). Owner-provided values are never invented: a missing
field is a `bridge_config_missing` blocker naming it.

Every bridge receipt keeps the Lenovo result contract and adds `mode: "bridge"`,
`job_id`, the original `op_id`, and `links` (`issue`/`parent` canonical URLs).
`bridge_request_conflict` refuses an `--op-id` reused with a different request.

The Dell state directory (`T_JIRA_BRIDGE_STATE_DIR`) also stores the route that
first carried each `--op-id` and a per-job binding of command, request digest,
op-id and route. After a settings change, repeating an unknown write refuses
with `bridge_route_changed` instead of publishing the same operation to the new
queue; `status`/`resume` keep recovering the original job on its original
route. `--job-id <32hex>` accepts only a job this state published for the same
command, digest and op-id (and the same issue for a read): another job, another
issue, or a read under `confirm` refuses with `bridge_job_mismatch` /
`bridge_job_unbound` before any result is exposed and before any new
submission.

## Workflows

1. **Read**: `read-fields --issue LEL-1 --fields summary,status` (also
   `extract`, `siblings`, `search`). Results that exceed the envelope are stored
   as chunks; with both shared folders configured, `read-chunk` reads the same
   chunk on Dell. Without them the receipt reports the chunk handle and the
   chunk stays Lenovo-local.
2. **Plan then confirm**: writes plan with `--op-id` and return
   `AwaitingConfirmation` plus a `confirmation` digest. Inspect the plan, then
   run `confirm --op-id <id> --digest <digest>` exactly once. The original
   `--op-id` travels unchanged through Dell, Lenovo, and recovery.
3. **Unknown or interrupted**: never resubmit. `status --op-id <id>` reads the
   current state; `resume --op-id <id>` reuses the original signed job when one
   is still pending, otherwise asks Lenovo to reconcile the original operation.
   A repeated plan/confirm with the same `--op-id` and identical request replays
   the cached receipt; only `--job-id <32hex>` re-reads a job this Dell state
   published for that same request.
4. **Planning auth failure**: a 401 during planning is a planning failure, not
   a write attempt. The receipt keeps `error.phase: "planning"` and
   `error.mutation: "not_attempted"`, exits `1`, and is cached as `no_mutation`.

## Transport safety

Dell renders the Lenovo argv once for the `powershell` dialect. Values that
cannot travel inside the double-quoted launcher (double quotes, CR/LF, NUL) are
carried as base64 env assignments inside the same script; a rendered command
above the safe size refuses with `bridge_command_too_large`. File inputs
(`comment --fragments`, `create-subtask --file`) are staged onto the shared LAN
folder and rewritten to their Lenovo path; without both shared folders the call
refuses with `input_staging_required` before publishing. Never place a token,
cookie, or secret in argv, a staged file, a receipt, or the queue.

Exit codes are unchanged: `0` success, `1` operational failure/unknown, `2`
invalid request or bridge configuration, `6` incomplete result. A bridge wait
expiry is `state: "Unknown"` with exit `1` and same-id `status`/`resume`
actions; it is never completion.

Set `NODE_USE_SYSTEM_CA=1` in the Node environment that executes the CLI
(the launcher does this) so the corporate CA resolves from the host store; TLS verification stays enabled.
See `docs/jira-protocol.md` for explicit Lenovo HTTP authorization requirements.

## Local evaluation

Run `scripts/t-jira-eval.mjs` explicitly for offline evaluation; its optional
output and baseline paths are local. Calls append metadata to
`~/.config/task-runner/logs/t-jira.jsonl` by default (`T_JIRA_LOG_FILE`
overrides; records include `mode` and `job_id`). Operation and chunk locations
can be overridden with `T_JIRA_STATE_DIR` and `T_JIRA_CHUNK_DIR`; Dell transport
recovery state uses `T_JIRA_BRIDGE_STATE_DIR` (default `~/.t-jira/bridge`).

Offline coverage: `node --test tests/t_jira/` and
`python -m unittest discover -s tests/lan_bridge -p "test_t_jira_bridge_transport.py" -v`.
No test reaches Jira or a second host.

## Managed HTTP authentication (opt-in)

See [managed HTTP login](t-jira-auth.md) for the local Lenovo provider contract, secure session storage and same-operation recovery. This route is experimental until operator-backed ID Hub acceptance; Bearer remains the default; managed and manual are explicit alternatives.
