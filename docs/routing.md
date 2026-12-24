# Temporary Routing Exceptions (`scripts/routing_guard.py`)

The routing guard for `gitlab` and `jira` is **protected by default** (`default_state: protected`) with no agent isolation. Temporary exceptions apply only to an exact shared command until explicit `enable` or expiry, and require direct user confirmation (`--user-authorized`). Never pass secrets in commands or audit logs.

## Full CLI Invocations

```text
routing --help --json
routing disable --service gitlab|jira --command "<TEXT>" --user-authorized [--minutes 10]
routing enable --service gitlab|jira --command "<TEXT>"
routing status --service gitlab|jira --command "<TEXT>"
```

- `routing --help --json` outputs the indexed schema (`routing-guard-cli/1`).
- `--minutes` defaults to `10` (configurable `1..1440`).
- `--user-authorized` is required for `disable` and confirms a direct user request.
- **Post-operation cleanup**: after completing the authorized operation, explicitly run `routing enable --service <SERVICE> --command "<TEXT>"` followed by `routing status --service <SERVICE> --command "<TEXT>"` to verify the guard is `protected` again.

## Python Interface & Fixtures

- `scripts/routing_guard.py` exposes `main(argv) -> int` (`argv` excludes `routing`) and `is_disabled(service, raw_command) -> bool`.
- Exceptions are **string-only** and match only the exact raw command string; structured `argv` lists/sequences (e.g., `["glab", "search", "foo --closed"]` or `["glab", "search", "foo", "--closed"]`) are not authorized by a joined string permission (`"glab search foo --closed"`).
- `T_ROUTING_STATE_DIR` overrides the state directory for isolated test fixtures.
- Audit entries are secret-free.
