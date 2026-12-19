"""Transfer-review command schema additions."""

from __future__ import annotations

from typing import Any

TRANSFER_REVIEW_SPEC: dict[str, Any] = {
    "name": "transfer-review",
    "kind": "write",
    "supports_plan": True,
    "summary": "Plan and safely transfer approved GitHub PR review comments to a GitLab MR with freshness, duplicate, content and readback checks",
    "constraints": [
        "exactly_one_of: --plan | --apply",
        "--input-file supplies an offline t-gitlab/transfer-review-input/1 snapshot; otherwise PR metadata is read read-only via gh using explicit --repo",
        "apply re-reads GitLab SHA, diff lines and existing discussions before writes and retries only missing comments",
    ],
    "options": [
        {"name": "--pr", "type": "integer", "required": True, "help": "GitHub pull request number"},
        {"name": "--repo", "type": "string", "help": "Explicit GitHub repository owner/name for live PR reads (required without --input-file)"},
        {"name": "--apply", "type": "boolean", "help": "Execute approved comment transfers after mandatory safety checks"},
        {"name": "--url", "type": "string", "help": "Target GitLab MR URL override (default: Mirror of <MR_URL> in PR body or snapshot)"},
        {"name": "--input-file", "type": "string", "help": "UTF-8 JSON snapshot of GitHub PR comments, user responses and target MR metadata"},
        {"name": "--input-sha256", "type": "string", "help": "Verify exact input snapshot bytes; set automatically by the Dell bridge"},
        {"name": "--expected-sha", "type": "string", "help": "Expected 40-hex GitLab MR head SHA for apply freshness checks"},
    ],
}
