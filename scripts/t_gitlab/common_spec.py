"""Common CLI options and signed bridge route discovery contract."""

from __future__ import annotations

from typing import Any

BRIDGE_TARGET_CONTRACT: dict[str, Any] = {
    "selection": "--target selects one declared t-lan profile as a complete signed bridge route",
    "configuration": "--config, then T_LAN_CONFIG, then t-lan's default config path",
    "overrides": "Explicit route overrides must match the profile; --wait/--poll only adjust observation",
    "paths": "Route paths must be absolute and contain no parent-directory traversal (..)",
    "recovery": "status/resume restore the saved route by op-id, before any key read or cached return",
    "identity": "A saved route cannot switch target, queue, key, format, working directory or Lenovo parameters",
    "output": "Named calls report target/op_id/job_id when known; key paths and key contents stay private",
    "legacy": "Without --target or a saved named route, the previous manual configuration contract applies",
}

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--mode", "type": "string", "choices": ["auto", "bridge", "lenovo-local"], "default": "auto", "help": "Host mode"},
    {"name": "--op-id", "type": "string", "help": "Operation ID for idempotent resume"},
    {"name": "--plan", "type": "boolean", "help": "Dry-run plan (read/write commands only)"},
    {"name": "--dry-run", "type": "boolean", "help": "Alias for --plan (read/write commands only)"},
    {"name": "--target", "type": "string",
     "help": "Declared t-lan profile; select the whole route and retain it for same-op recovery"},
    {"name": "--queue", "type": "string", "help": "Signed LAN bridge queue dir"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"], "default": None, "help": "Key encoding"},
    {"name": "--lenovo-python", "type": "string", "help": "Lenovo Python path"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Lenovo repo path"},
    {"name": "--shared-dell-dir", "type": "string", "help": "Dell SMB share path"},
    {"name": "--shared-lenovo-dir", "type": "string", "help": "Lenovo SMB share path"},
    {"name": "--chunk-dir", "type": "string", "help": "Chunk dir override"},
    {"name": "--state-dir", "type": "string", "help": "State dir override"},
    {"name": "--log-file", "type": "string", "help": "JSONL log path override"},
    {"name": "--config", "type": "string", "help": "Legacy lan-bridge.json, or t-lan targets config when --target is used"},
    {"name": "--wait", "type": "float", "help": "Wait timeout (s)"},
    {"name": "--poll", "type": "float", "help": "Poll interval (s)"},
    {"name": "--job-timeout", "type": "integer", "help": "Worker timeout (1..600s)"},
]
