"""Single source of truth for t-git commands, help, and workflows."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .command_specs import COMMAND_SPECS, PAIR_OPTIONS, PASSTHROUGH_OPTIONS

INVOCATION_SPEC: dict[str, Any] = {
    "logical_command": "t-git",
    "powershell_resolver": "skills/t-git/scripts/resolve.ps1",
    "powershell_prefix": "& $py -X utf8 $cli",
    "mapping_rule": ("Replace leading `t-git` in command/workflow/next_actions strings "
                     "with `& $py -X utf8 $cli` (or call resolve.ps1 <args>) from any cwd."),
}

COMMON_OPTIONS: list[dict[str, Any]] = [
    {"name": "--log-file", "type": "string", "help": "JSONL call log path override"},
]

EXIT_CODES = {
    "0": "Success (read reconciled or mutation verified)",
    "1": "Blocked, divergent, or verification mismatch",
    "2": "Invalid input or configuration refusal",
    "3": "Unknown/unavailable evidence; reconcile before retrying",
    "4": "Local or remote state conflict",
    "6": "Incomplete provider evidence",
}


def get_command_spec(name: str) -> dict[str, Any] | None:
    return next((item for item in COMMAND_SPECS if item["name"] == name), None)


def render_json_help(command: str | None = None) -> dict[str, Any]:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return {"schema": SCHEMA_VERSION, "ok": False,
                    "error": {"code": "unknown_command", "message": f"Unknown command: {command}"}}
        return {"schema": SCHEMA_VERSION, "ok": True, "program": "t-git",
                "invocation": INVOCATION_SPEC, "command": spec,
                "common_options": COMMON_OPTIONS, "exit_codes": EXIT_CODES}
    return {
        "schema": SCHEMA_VERSION, "ok": True, "program": "t-git",
        "description": ("Agent-first unified Git delivery over private GitHub (gh on Dell) "
                        "and corporate GitLab (t-gitlab on Lenovo) plus the signed Dell-Lenovo routes."),
        "invocation": INVOCATION_SPEC, "command_count": len(COMMAND_SPECS),
        "commands": COMMAND_SPECS, "common_options": COMMON_OPTIONS,
        "exit_codes": EXIT_CODES,
    }


def render_workflows() -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION, "ok": True, "command": "workflows",
        "invocation": INVOCATION_SPEC,
        "workflows": [
            {"name": "Synchronize one explicit mirror base from GitLab remote", "steps": [
                "Use the pinned first-export flow and explicit targets in docs/t-git-sync-base.md",
                "t-git sync-base --config <ABS_CONFIG> --op-id <STABLE_ID> --source-job-id <PLAN_JOB> --plan",
                "Review plan_sha256, source SHA, and old target SHAs",
                "Obtain a fresh signed first-export job after the plan",
                "t-git sync-base --config <ABS_CONFIG> --op-id <STABLE_ID> --source-job-id <APPLY_JOB> --plan-sha256 <PLAN_SHA>",
                "On unknown repeat the same plan digest and op-id with fresh source evidence; attempted writes are readback-only",
            ]},
            {"name": "Plan a mapped source fast-forward and verify both sides", "steps": [
                "Use the explicit direction and config documented in docs/t-git-pair.md",
                "t-git sync-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan",
                "t-git sync-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan-sha256 <PLAN_SHA>",
                "For unavailable history, obtain the pinned local objects and make a new read-only plan",
                "For metadata/history conflicts, follow typed input and replan after resolution; do not apply the rejected digest",
                "Before a plan digest exists retry --plan on read failure; after consent, make a new plan",
                "On unknown after apply repeat the same apply with the original config, digest, op-id and state-dir; never resubmit",
            ]},
            {"name": "Verify paired merges or retain the original source for missing approval", "steps": [
                "t-git merge-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan",
                "t-git merge-pair --config <ABS_CONFIG> --op-id <STABLE_ID> --plan-sha256 <PLAN_SHA>",
                "Use completion:true for native completion; follow typed input and resume the same authorized operation",
            ]},
            {"name": "Preserve the original GitHub source while obtaining a GitLab approval", "steps": [
                "Use this helper after canonical GitLab merge guards report a missing required approval",
                "t-git retain-source --config <ABS_CONFIG> --op-id <STABLE_ID> --plan",
                "t-git retain-source --config <ABS_CONFIG> --op-id <STABLE_ID>",
                "Read source_preserved or the typed input; merge_completed remains false",
                "On unknown, repeat the same config/op-id/state-dir for read-only recovery",
            ]},
            {"name": "Inspect, prepare and verify an explicit local stack rewrite", "steps": [
                "t-git stack-inspect --config <ABS_CONFIG>",
                "t-git stack-prepare --config <ABS_CONFIG> --plan",
                "t-git stack-prepare --config <ABS_CONFIG> --artifact-dir <NEW_ABS_DIR>",
                "Save artifact_sha256 from the preparation receipt",
                "t-git stack-verify --artifact-dir <ABS_DIR> --artifact-sha256 <SAVED_DIGEST>",
                "Add --pair-config-file <ABS_LINKS> to stack-inspect and stack-verify for exact paired DAG and lease-plan evidence",
                "Result is read-only preparation; paired publication requires a verified owner route",
            ]},
            {"name": "Publish a verified stack rewrite by exact per-provider lease", "steps": [
                "t-git stack-publish --config <ABS_PUBLISH_CONFIG> --plan",
                "Save publication_plan.publication_plan_sha256 from the plan receipt",
                "Set authorize:['publish-rewrite'] only after reviewing that plan digest",
                "t-git stack-publish --config <ABS_PUBLISH_CONFIG> --op-id <STABLE_ID> --plan-sha256 <PLAN_SHA>",
                "Read back both providers after every layer; layers publish in DAG order",
                "On unknown, rerun the same config/op-id/state-dir for readback only; never repeat an unknown child",
            ]},
            {"name": "Reconcile a mirrored MR/PR pair before review", "steps": [
                "t-git compare --github-pr <PR_URL> --gitlab-mr <MR_URL> --mapping-file <MAPPING>",
                "t-git compare ... --repo <local-mirror>  # add commit order and patch proof",
                "Read equivalence.verdict: exact | patch-equivalent | divergent | unavailable",
            ]},
            {"name": "Prepare the corporate base through Lenovo", "steps": [
                "t-git deliver --config <BASE_CONFIG> --plan",
                "t-git deliver --config <BASE_CONFIG>",
                "The base request is submitted through the standard signed "
                "bridge client; baseSha comes from the verified import, and a "
                "published job whose result is not ready returns exit 3 with "
                "the same job id to resume",
            ]},
            {"name": "Transfer a task branch without publishing", "steps": [
                "t-git deliver --config <TRANSFER_CONFIG> --plan",
                "t-git deliver --config <TRANSFER_CONFIG>  # authorize import only",
                "Read the transfer readback; no push and no MR happen on this intent",
            ]},
            {"name": "Import and push a selected branch, then open the MR separately", "steps": [
                "t-git deliver --config <BRANCH_CONFIG> --plan",
                "t-git deliver --config <BRANCH_CONFIG>  # authorize import and push",
                "Read outcome=published and the exact SHA; then t-gitlab create-mr",
            ]},
            {"name": "Mirror a GitHub PR to a GitLab Draft/Ready MR", "steps": [
                "t-git mirror-pr --pr <NUMBER_OR_URL> --config <ABS_CONFIG> --plan",
                "t-git mirror-pr --pr <NUMBER_OR_URL> --config <ABS_CONFIG> --draft [--squash] --op-id <STABLE_ID>",
                "Read outcome, checks, and equivalence; resume the same op-id on partial failure",
                "Use --ready-if-clean to promote only after equivalence and clean checks",
            ]},
            {"name": "Restore exact npm dependencies offline", "steps": [
                "t-git deps-restore --config <DEPS_CONFIG> --plan",
                "t-git deps-restore --config <DEPS_CONFIG>",
                "t-git deps-restore --config <DEPS_CONFIG> --verify-only  # re-prove offline",
            ]},
            {"name": "Measure agent ergonomics without network", "steps": [
                "t-git eval --metrics-out <METRICS_JSONL>",
                "t-git eval --baseline <PRIOR_JSON> --metrics-out <METRICS_JSONL>",
            ]},
        ],
    }


def render_human_help(command: str | None = None) -> str:
    if command:
        spec = get_command_spec(command)
        if spec is None:
            return f"Unknown command: {command}\nRun `{INVOCATION_SPEC['powershell_prefix']} --help`."
        lines = [f"t-git {spec['name']} - {spec['summary']}", "",
                 f"Kind: {spec['kind']} | Supports --plan: {bool(spec.get('supports_plan'))}"]
        if spec.get("constraints"):
            lines += ["", "Constraints:", *[f"  - {item}" for item in spec["constraints"]]]
        lines += ["", "Options:",
                  *[f"  {opt['name']:<20} {opt['type']}"
                    f"{' (required)' if opt.get('required') else ''} - {opt['help']}"
                    for opt in spec["options"]],
                  "", "Common options:",
                  *[f"  {opt['name']:<20} {opt['type']} - {opt['help']}" for opt in COMMON_OPTIONS],
                  "", f"Run `{INVOCATION_SPEC['powershell_prefix']} {spec['name']} --help --json`."]
        return "\n".join(lines)
    lines = [
        "t-git - Agent-First unified Git delivery (GitHub PR <-> GitLab MR <-> Lenovo routes)",
        f"Invoke from any cwd via `skills/t-git/scripts/resolve.ps1` "
        f"(`{INVOCATION_SPEC['powershell_prefix']} <command> ...`).",
        "",
        "AGENT RULES:",
        "  1. `compare` is read-only. Pairing is proven by the private mirror mapping; "
        "titles are never matched.",
        "  2. `deliver` names its intent: base | transfer | branch. Branch pushes need "
        "explicit `push` authorization; MRs are never created here.",
        "  3. `deps-restore` requires exactly one Lenovo source and proves offline "
        "`npm ci` in a disposable copy.",
        "  4. Every result is compact JSON with stable fields and `next_actions`. "
        "Errors carry code, hint, and exit code.",
        "  5. Unknown evidence is never success: reconcile the same job/op before retrying.",
        "",
        "COMMANDS:",
        *[f"  {item['name']:<14} [{item['kind']:<6}] {item['summary']}"
          for item in COMMAND_SPECS],
        "",
        "EXIT CODES:",
        *[f"  {code}  {text}" for code, text in EXIT_CODES.items()],
        "",
        "Use `<command> --help` or `--help --json` for exact options; "
        "`workflows` shows multi-step examples.",
    ]
    return "\n".join(lines)
