"""Deterministic Mechanic 1 agent workflows, invocation conventions, and domain boundaries."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION

INVOCATION_SPEC: dict[str, str] = {
    "powershell_prefix": "& $py -X utf8 scripts/t-lan.py",
    "windows_cmd_prefix": "python scripts\\t-lan.py",
    "note": "Always run via resolved Python 3 interpreter (e.g. uv python find).",
}

BOUNDARY_RULES: dict[str, str] = {
    "publication_contents": "Caller-owned: t-lan never fabricates MR text, Jira payloads, or arbitrary script content.",
    "jira": "Use scripts/t-jira.mjs (docs/t-jira.md) on Lenovo; t-lan refuses inline Jira API/CLI calls.",
    "git_and_gitlab": "Use t-gitlab (scripts/t-gitlab.py) for GitLab MR/CI and docs/dell-lan.md for branch transport/push.",
    "unknown_recovery": "Always check original op_id/job_id first (`status`/`wait`); never blindly resubmit inconclusive or in-flight submissions.",
    "mac_verification": "Tampered/unverifiable envelopes always refuse (exit 5) across both --job-id and --op-id lookups.",
}


def render_workflows() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "ok": True,
        "command": "workflows",
        "invocation": INVOCATION_SPEC,
        "boundaries": BOUNDARY_RULES,
        "workflows": [
            {
                "name": "short_job_roundtrip",
                "summary": "Validate offline, preview plan, submit one signed job on Dell, and verify MAC-bound result.",
                "steps": [
                    "t-lan validate --target-command run --target default --dialect powershell --command \"Write-Output 'ok'\"",
                    "t-lan run --target default --dialect powershell --command \"Write-Output 'ok'\" --op-id op-check-1 --plan",
                    "t-lan run --target default --dialect powershell --command \"Write-Output 'ok'\" --op-id op-check-1",
                ],
            },
            {
                "name": "status_and_same_id_wait",
                "summary": "Query status or resume waiting on the SAME op_id/job_id after interruption or timeout without replaying.",
                "steps": [
                    "t-lan status --target default --op-id <op-id>",
                    "t-lan status --target default --job-id <job-id>",
                    "t-lan wait --target default --op-id <op-id>",
                ],
            },
            {
                "name": "standalone_offline_eval",
                "summary": "Run standalone offline fixture agent evals (first run writes metrics; subsequent runs compare baseline).",
                "steps": [
                    "& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\\t-lan-eval.jsonl",
                    "& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\\t-lan-eval.jsonl --baseline $env:TEMP\\t-lan-eval.jsonl",
                ],
            },
        ],
    }
