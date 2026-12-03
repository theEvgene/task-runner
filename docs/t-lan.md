# `t-lan` — Standalone Signed LAN Bridge CLI (Mechanic 1)

`scripts/t-lan.py` (`scripts/t_lan/`) is the agent-first Dell-to-Lenovo single-queue CLI built over the canonical repository bridge (`scripts/lan_bridge/lan_bridge.py`, `scripts/lan_bridge/wait.py`, `scripts/lan_bridge/syntax.py`, `scripts/lan_bridge/managed_write.py`, and `scripts/dell_lan/shell_command.py`).

All existing `scripts/lan_bridge/`, `scripts/lenovo_worker/`, and `scripts/dell_lan/` callers remain unchanged and supported.

## Scope & Guarantees

- **Prepare on Dell -> Submit -> MAC-Verified Result (`t-lan run`)**:
  - Validates command syntax (`syntax.check`), renders `--argv-json` deterministically via `shell_command.build_for_transport`, enforces the short-job cap (`<= 600s`, single command; packed `;`, `&&`, `||`, multiline scripts refuse with split guidance for separate `t-lan run` calls), and enforces ownership boundaries (Git/GitLab -> `t-gitlab`, Jira -> `t-jira`).
  - Binds `workingDirectory` and `expectedWorkingDirectory`, loads the 32-byte key via `lan_bridge.load_key` (rejecting keys inside queue, share, or repo), seals the payload, publishes to `jobs/<id>.json`, and waits for a MAC-verified result classified via `wait.classify_result`.
- **One Named/Default Queue & Deterministic Same-ID Resume**:
  - Resolves either `--config` (`task-runner/lan-bridge-config/1` or named `--target` in `task-runner/lan-targets/1`) or explicit `--queue` / `--key-file` / `--lenovo-checkout`.
  - Supplying `--op-id` persists `(request_digest, job_id, status)` atomically before publishing; repeating `--op-id` with matching parameters (`command`, `dialect`, `cwd`, `expected_cwd`, `timeout`, `max_output`, `return_files`, `claims`) resumes on the same `job_id` without a second publish. Changing parameters refuses (`op_id_request_mismatch`, exit `2`).
- **Non-Replay of Inconclusive Prior Submissions**:
  - Interrupted `submitting` operations, `submit_failed`, or absent queue files for an existing `--op-id` refuse replay (`exit 3`, `resubmit_performed: false`) and direct you to `t-lan status` / `t-lan wait`.
- **Tampered MAC Refused by Both ID Forms**:
  - `t-lan status --job-id <id>`, `t-lan status --op-id <op-id>`, and `t-lan run --op-id <op-id>` all verify live queue envelopes and refuse tampered/unverifiable envelopes with exit `5` (`refused`), even when an earlier cached completion exists.

## Discovery, Validation & Redacted Local Logging

`scripts/t_lan/spec.py` is the single metadata source for all `6` commands (`<= 20` ceiling). `--help`, `--help --json`, and no-arg help perform zero queue, state, or log writes:

```powershell
$py = & uv python find
& $py -X utf8 scripts/t-lan.py --help
& $py -X utf8 scripts/t-lan.py --help --json
& $py -X utf8 scripts/t-lan.py workflows
& $py -X utf8 scripts/t-lan.py validate --target-command run --command "Write-Output 'ok'"
& $py -X utf8 scripts/t-lan.py run --op-id op-check-1 --command "Write-Output 'ok'" --plan
```

Invocation log precedence is `--log-file` -> `T_LAN_LOG_FILE` -> `~/.config/task-runner/logs/t-lan.jsonl`. Every command execution (including parse failures, invalid UTF-8 `--command-file` inputs, and refusals) appends one `t-lan/log/1` JSONL record with `op_id`, `command`, `target`, `job_id`, `status`, `exit_code`, `duration_ms`, `error_code`, `error_reason`, and redacted `args` (including sanitized `--argv-json` and `--command` arguments).

## Exit Codes

| Exit | Meaning |
| ---- | ------- |
| `0`  | Success (MAC-verified completion, clean `--plan` / `validate` / `eval`) |
| `1`  | Verified worker failure (`status == error` or `exit_code != 0`) |
| `2`  | Invalid CLI args, invalid UTF-8 input, packed operation refused, boundary violation, or missing/mismatched config |
| `3`  | Bridge wait timeout, unknown state, or inconclusive prior submission (**never blindly replay**) |
| `4`  | State/file lock contention or conflict (`state_lock_error`) |
| `5`  | Tampered/unverifiable queue envelope or failed MAC verification (`refused`) |

## Standalone Offline Fixture Evals

Run on-demand offline fixture evaluations (never runs in CI/pre-commit; uses disposable temporary directories):

```powershell
# First run (writes initial metrics):
& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\t-lan-eval.jsonl
# Subsequent run (compares against existing baseline):
& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\t-lan-eval.jsonl --baseline $env:TEMP\t-lan-eval.jsonl
```

## Best-Practice Alignment

- **Applied practices**: single `spec.py` metadata source for CLI & help; non-mutating zero-log human/JSON help with embedded rules and `log_file`; compact `t-lan/1` JSON output and structured errors with `next_actions`; secret-safe JSONL logging (including parsed `--argv-json` redaction); passive `AGENTS.md` pointer + short guide; `--plan`/`--dry-run` + offline `validate`; locked atomic `--op-id` state; on-demand offline `eval` with baseline check.
- **Justified non-applicability**:
  - **Practice #1 (MCP over CLI)**: Shell access already hosts the HMAC-signed local file queue; adding an MCP server gives no security gain over HMAC envelopes, while `--help --json` avoids context bloat.
  - **Practice #5 (Semantic discovery)**: `6` commands (`<= 20` threshold in `scripts/t_lan/spec.py`).
