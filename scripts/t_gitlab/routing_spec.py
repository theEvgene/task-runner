"""Routing guard command specification for t-gitlab."""

from __future__ import annotations

from typing import Any

ROUTING_SPEC: dict[str, Any] = {
    "name": "routing",
    "kind": "local",
    "supports_plan": False,
    "summary": "Manage temporary routing guard exceptions (disable, enable, status)",
    "options": [
        {"name": "--service", "type": "string", "help": "Service name: gitlab or jira"},
        {"name": "--command", "type": "string", "help": "Exact raw command string"},
        {"name": "--minutes", "type": "integer", "help": "Exception duration in minutes (default: 10, max: 1440)"},
        {"name": "--user-authorized", "type": "boolean", "help": "Confirms direct user request for disable"},
    ],
}
