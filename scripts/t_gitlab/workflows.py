"""Offline workflow examples and the shared PowerShell invocation mapping."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION

BRANCH_PUSH_COMMAND = "& $py -X utf8 (Join-Path $checkout 'scripts/dell_lan/branch_push.py') --config <CONFIG>"

INVOCATION_SPEC: dict[str, Any] = {
    "logical_command": "t-gitlab",
    "windows_cmd_prefix": r'"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd"',
    "powershell_resolver": "skills/t-gitlab/scripts/resolve.ps1",
    "powershell_prefix": "& $py -X utf8 $cli",
    "mapping_rule": "Replace leading `t-gitlab` in command/workflow/next_actions strings with `& $py -X utf8 $cli` (or call resolve.ps1 <args>) from any cwd.",
}


def render_workflows() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION, "ok": True, "command": "workflows", "invocation": INVOCATION_SPEC,
        "chunk_split_protocol": "Oversized discussion notes split into parts retaining note.id/author plus body_part/body_total_parts and chunked_part/chunked_total_parts; join body parts in order.",
        "workflows": [
            {"name": "Apply one local commit to an open MR from its Dell project", "steps": [
                "t-gitlab apply-commit --url <MR_URL> --commit <LOCAL_COMMIT>",
            ]},
            {"name": "Publish a branch without an MR", "steps": [
                BRANCH_PUSH_COMMAND,
                "Read the same job with --config <CONFIG> --job-id <ID>. Use --reconcile for a terminal unknown result.",
            ]},
            {"name": "Triage and reply to unresolved MR discussions", "steps": [
                "t-gitlab discussions --url <MR_URL> --unresolved",
                "t-gitlab read-chunk --handle <DISC_HANDLE> --chunk <N>  # repeat while has_more is true",
                "t-gitlab reply --url <MR_URL> --discussion-id <ID> --body <TEXT> --op-id <OP_ID>",
                "t-gitlab resolve --url <MR_URL> --discussion-id <ID> --resolved",
            ]},
            {"name": "Review diff, leave strict inline comment, and approve pinned SHA", "steps": [
                "t-gitlab overview --url <MR_URL>",
                "t-gitlab diff --url <MR_URL>",
                "t-gitlab read-chunk --handle <DIFF_HANDLE> --chunk 1  # continue with next_chunk while has_more=true",
                "Use the generated comment_line action for its position; for another line, save its inline_positions entry as UTF-8 JSON and run t-gitlab comment-line --url <MR_URL> --position-file <FILE> --body <TEXT> --op-id <OP_ID>",
                "t-gitlab approve --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>",
            ]},
            {"name": "Inspect CI failure separately, retry failed job, and verify new attempt", "steps": [
                "t-gitlab overview --url <MR_URL>",
                "t-gitlab pipeline-verify --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON>",
                "t-gitlab job-log --url <MR_URL> --job-id <JOB_ID>",
                "t-gitlab job-retry --url <MR_URL> --job-id <JOB_ID> --op-id <OP_ID>",
                "t-gitlab job-log --url <MR_URL> --job-id <NEW_JOB_ID>  # inspect returned new_job_id",
            ]},
            {"name": "Rebase MR onto latest target tip and conditionally resume", "steps": [
                "t-gitlab rebase --url <MR_URL> --expected-sha <SHA> --plan",
                "t-gitlab rebase --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>",
                "t-gitlab resume --op-id <OP_ID>  # only if rebase exited 3/5 (rebase_in_progress or unknown)",
            ]},
            {"name": "Recover interrupted operation safely", "steps": [
                "t-gitlab status --op-id <OP_ID>",
                "t-gitlab resume --op-id <OP_ID>",
            ]},
        ],
    }
