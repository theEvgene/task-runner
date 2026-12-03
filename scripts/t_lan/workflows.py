"""Deterministic agent workflows, invocation conventions, and domain boundaries for t-lan."""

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
    "worker_launch_vs_canary": "worker-start proves process_started only (job_outcome=not-evaluated); run canary to prove queue_verified.",
    "unknown_recovery": "Always check original op_id/job_id first (status/wait/recover); never blindly resubmit.",
    "host_bound_authority": "Dell never observes Lenovo PIDs or launches workers locally; pass --via <secondary> for Lenovo host-local diagnose/recover/out-of-Job-Object launch.",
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
                "summary": "Validate offline, preview plan, submit short job on Dell, and verify MAC-bound result.",
                "steps": [
                    "t-lan validate --target-command run --target primary --dialect powershell --command \"Write-Output 'ok'\"",
                    "t-lan run --target primary --dialect powershell --command \"Write-Output 'ok'\" --op-id op-check-1 --plan",
                    "t-lan run --target primary --dialect powershell --command \"Write-Output 'ok'\" --op-id op-check-1",
                ],
            },
            {
                "name": "post_publication_pipeline",
                "summary": "Run ordered short post-publication checks stopping immediately on first failure or unknown.",
                "steps": [
                    "t-lan pipeline --target primary --steps-file steps.json --op-id op-pipe-1 --plan",
                    "t-lan pipeline --target primary --steps-file steps.json --op-id op-pipe-1",
                ],
            },
            {
                "name": "host_bound_recovery_and_launch_via_secondary",
                "summary": "Diagnose queues, relay primary crash inspection/settlement and out-of-Job-Object worker start via healthy secondary, then run bound canary.",
                "steps": [
                    "t-lan diagnose --all-targets --config targets.json",
                    "t-lan diagnose --target primary --via secondary --config targets.json",
                    "t-lan status --target primary --op-id <op-id>",
                    "t-lan recover --target primary --job-id <job-id> --via secondary --plan",
                    "t-lan recover --target primary --job-id <job-id> --via secondary --settle-crash",
                    "t-lan worker-start --target primary --via secondary --config targets.json",
                    "t-lan canary --target primary --config targets.json",
                ],
            },
            {
                "name": "standalone_offline_eval",
                "summary": "Run standalone offline fixture agent evals with baseline regression check (on-demand only).",
                "steps": [
                    "& $py -X utf8 scripts/t-lan.py eval --metrics-out $env:TEMP\\t-lan-eval.jsonl --baseline $env:TEMP\\t-lan-eval.jsonl",
                ],
            },
        ],
    }
