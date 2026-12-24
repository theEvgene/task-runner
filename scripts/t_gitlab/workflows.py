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
            {"name": "Remediate reviewed blockers with approval on one exact SHA", "steps": [
                "t-gitlab remediation-overview --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON>",
                "Read selected discussions and failed job evidence. Keep only reviewed addressed threads and safe retry jobs in decisions_template; set their addressed/safe_to_retry assertions to true and save as UTF-8 JSON.",
                "t-gitlab remediate-mr --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON> --decisions-file <DECISIONS_JSON> --op-id <OP_ID> --plan",
                "t-gitlab remediate-mr --url <MR_URL> --expected-sha <SHA> --profile-file <PROFILE_JSON> --decisions-file <DECISIONS_JSON> --op-id <OP_ID>",
                "Follow returned input for remaining blockers. Recover unknown writes or recheck pending CI with t-gitlab resume --op-id <OP_ID>; completed returns the saved readiness observation.",
            ]},
            {"name": "Apply one local commit to an open MR from its Dell project", "steps": [
                "t-gitlab apply-commit --url <MR_URL> --commit <LOCAL_COMMIT>",
            ]},
            {"name": "Update MR title/description with offline plan, verification, diagnostics, and same-op recovery", "steps": [
                "t-gitlab update-mr --url <MR_URL> --title <TITLE> --description-file <DESC_MD> --plan",
                "t-gitlab update-mr --url <MR_URL> --title <TITLE> --description-file <DESC_MD> --op-id <OP_ID>",
                "Verify ok=true and readback fields; inspect diagnostics/unknowns if present.",
                "On exit 3/5 or unknown outcome, recover with t-gitlab status --op-id <OP_ID> then t-gitlab resume --op-id <OP_ID>; never resubmit.",
            ]},
            {"name": "Control Lenovo auto-merge from Dell over the signed bridge", "steps": [
                "t-gitlab auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --plan  # offline validation",
                "t-gitlab auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --target-branch <BRANCH> --observe-only --op-id <OP_ID>",
                "t-gitlab auto-merge enable --host <GITLAB_HOST> --project <GROUP/PROJECT> --resolve-discussions --op-id <OP_ID>",
                "t-gitlab auto-merge status --op-id <OP_ID>  # or: list, history --limit 20",
                "t-gitlab auto-merge exclude --url <MR_URL> --op-id <OP_ID>  # include restores an excluded MR",
                "t-gitlab auto-merge unpause --url <MR_URL> --op-id <OP_ID>  # explicit local reset for recoverable pause reasons",
                "t-gitlab auto-merge sync --op-id <OP_ID>",
                "t-gitlab auto-merge disable --op-id <OP_ID>",
                "On an unknown outcome recover with t-gitlab status/resume --op-id <OP_ID>; never resubmit with a fresh --op-id.",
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
            {"name": "Summarize several MRs independently", "steps": [
                "t-gitlab mr-summary --url <MR_URL_1> --url <MR_URL_2> --max-mrs 20",
                "t-gitlab mr-summary --url <MR_URL_1> --url <MR_URL_2> --profile-file <PROFILE_JSON>  # optional strict gate per MR",
            ]},
            {"name": "Wait for the exact pushed SHA pipeline", "steps": [
                "t-gitlab ci-wait --url <MR_URL> --expected-sha <PUSHED_SHA> --max-polls 10 --interval-seconds 15 --op-id <OP_ID>",
                "On transport unknown, t-gitlab resume --op-id <OP_ID>; inspect last_ci_observation separately from transport.",
                "t-gitlab job-log --url <MR_URL> --job-id <FAILED_JOB_ID> --expected-sha <PUSHED_SHA>",
                "t-gitlab job-log --url <MR_URL> --job-id <FAILED_JOB_ID> --attempt-summary --expected-sha <PUSHED_SHA>",
                "t-gitlab job-artifacts --url <MR_URL> --job-id <FAILED_JOB_ID> --expected-sha <PUSHED_SHA>",
            ]},
            {"name": "Submit an explicitly requested merge at the reviewed SHA (GitLab decides policy)", "steps": [
                "t-gitlab merge-mr --url <MR_URL> --expected-sha <SHA> --squash --keep-source-branch --op-id <OP_ID>",
                "t-gitlab resume --op-id <OP_ID>  # only if merge exited 3/5 or the result is unknown",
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
            {"name": "Select one named bridge target and recover its original job", "steps": [
                "t-gitlab overview --url <MR_URL> --target secondary --config <LAN_TARGETS_JSON> --plan",
                "t-gitlab overview --url <MR_URL> --target secondary --config <LAN_TARGETS_JSON> --op-id <OP_ID>",
                "Read target, op_id and job_id; on timeout keep the original operation",
                "t-gitlab status --op-id <OP_ID>",
                "t-gitlab resume --op-id <OP_ID>  # saved target/route; no repeated queue or key flags",
                "Keep the same --state-dir if it was explicitly selected on the original call",
            ]},
        ],
    }
