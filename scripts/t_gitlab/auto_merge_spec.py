"""Auto-merge command schema additions."""

from __future__ import annotations

from typing import Any

AUTO_MERGE_ACTIONS = ("enable", "disable", "status", "list", "history", "exclude", "include", "sync")

AUTO_MERGE_SPEC: dict[str, Any] = {
    "name": "auto-merge",
    "kind": "write",
    "supports_plan": True,
    "summary": "Control Lenovo auto-merge: enable/disable, status/list/history, exclude/include MRs, and sync",
    "constraints": [
        "positional action: enable | disable | status | list | history | exclude | include | sync",
        "enable requires --host and --project; optional --target-branch, --observe-only, --resolve-discussions",
        "exclude/include require --url; history accepts optional --limit (1-500); other actions take no action-specific options",
        "writes run on Lenovo via one signed bridge control(action, params) call; use --op-id and recover with status/resume",
    ],
    "options": [
        {"name": "--host", "type": "string", "help": "GitLab hostname (enable)"},
        {"name": "--project", "type": "string", "help": "GitLab group/project path (enable)"},
        {"name": "--target-branch", "type": "string", "help": "Target branch filter (enable)"},
        {"name": "--observe-only", "type": "boolean", "help": "Observe and report eligible MRs without merging (enable)"},
        {"name": "--resolve-discussions", "type": "boolean", "help": "Allow resolving handled discussions when merging (enable)"},
        {"name": "--url", "type": "string", "help": "Full GitLab MR URL (exclude/include)"},
        {"name": "--limit", "type": "integer", "help": "History result limit 1-500 (history)"},
    ],
}
