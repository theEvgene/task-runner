"""Single source of truth for t-git commands, help, and workflows."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION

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

PASSTHROUGH_OPTIONS: list[dict[str, Any]] = [
    {"name": "--queue", "type": "string", "help": "Signed LAN bridge queue dir (GitLab reads)"},
    {"name": "--key-file", "type": "string", "help": "32-byte HMAC key path (GitLab reads)"},
    {"name": "--key-format", "type": "string", "choices": ["raw", "base64"]},
    {"name": "--mode", "type": "string", "choices": ["auto", "bridge", "lenovo-local"]},
    {"name": "--lenovo-python", "type": "string", "help": "Lenovo Python path"},
    {"name": "--lenovo-checkout", "type": "string", "help": "Lenovo checkout path"},
    {"name": "--config", "type": "string", "help": "lan-bridge.json path"},
    {"name": "--chunk-dir", "type": "string", "help": "Chunk dir override"},
]

PAIR_OPTIONS: list[dict[str, Any]] = [
    {"name": "--config", "type": "string", "required": True, "help": "Absolute t-git-pair/1 JSON"},
    {"name": "--op-id", "type": "string", "required": True, "help": "Stable ID for plan/apply/readback"},
    {"name": "--plan-sha256", "type": "string", "help": "Exact SHA256 from the reviewed plan; required on apply"},
    {"name": "--state-dir", "type": "string", "help": "Durable local operation journal"},
]

COMMAND_SPECS: list[dict[str, Any]] = [
    {
        "name": "sync-base", "kind": "write", "supports_plan": True,
        "summary": "Fast-forward one explicit mapped base from a signed fresh GitLab remote export",
        "constraints": ["authorize sync-base; exact reviewed plan digest",
                        "fresh pinned first-import result; distinct post-plan result for apply/resume",
                        "private mapping and explicit targets; no non-fast-forward",
                        "exact destination SHA lease; checked-out and dirty local targets refuse",
                        "readback-only for previously attempted writes"],
        "options": [
            {**PAIR_OPTIONS[0], "help": "Absolute t-git-sync-base/1 JSON"},
            *PAIR_OPTIONS[1:],
            {"name": "--source-job-id", "type": "string", "help": "Fresh signed first-export job ID"},
        ],
    },
    {
        "name": "sync-pair", "kind": "write", "supports_plan": True,
        "summary": "Plan and synchronize a mapped pair's source history in an explicit direction",
        "constraints": ["read-only plan with exact plan SHA", "authorize sync-source and replan before apply",
                        "private GitHub mapping and same-project refs",
                        "fast-forward only, matching bases and metadata", "exact destination source lease",
                        "patch-equivalent requires anchored equal base and tip trees; never authorizes rewrite",
                        "unavailable history requires a new plan after obtaining local objects",
                        "metadata differences expose expected/desired digests; no proven conditional metadata write",
                        "no provider metadata write, force rewrite, or unknown mutation replay"],
        "options": PAIR_OPTIONS,
    },
    {
        "name": "merge-pair", "kind": "write", "supports_plan": True,
        "summary": "Verify a merged pair, retain the original source, or complete a provable native merge",
        "constraints": ["same exact original head", "real merge and target tree proof",
                        "create-only source retention with explicit authorization; replan after consent",
                        "completion:true requires complete-merge consent and restore-source consent for GitLab destination",
                        "native squash with expected head and proven equal trees; no target push or gate bypass",
                        "same operation resumes by readback after an unknown merge"],
        "options": PAIR_OPTIONS,
    },
    {
        "name": "stack-publish", "kind": "write", "supports_plan": True,
        "summary": "Publish a verified stack rewrite to both paired providers by exact lease",
        "constraints": [
            "requires a verified artifact digest and an explicit publish-rewrite authorization",
            "each linked pair config requires github_remote and delivery (owned checkout/worktree, receipt_dir, dialect); pair authorize stays empty",
            "apply requires the exact reviewed publication plan SHA-256",
            "fresh exact old-head lease on both providers before every write",
            "per-layer/per-provider journal is persisted before dispatch; unknown is never repeated",
            "same-op resume binds the stored plan and journal to exact live head and target guards",
            "only a proven pre-dispatch refusal stays retryable, with a bounded count",
            "rewritten history only; ordinary fast-forward delivery is unchanged",
            "no blind force, ref delete, rollback, MR/PR creation or gate bypass",
        ],
        "options": [
            {"name": "--config", "type": "string", "required": True,
             "help": "Absolute t-git-stack-publish/1 JSON"},
            {"name": "--op-id", "type": "string",
             "help": "Required for apply; stable ID reused for same-op recovery"},
            {"name": "--plan-sha256", "type": "string",
             "help": "Exact reviewed publication plan digest; required without --plan"},
            {"name": "--state-dir", "type": "string",
             "help": "Durable local operation journal"},
        ],
    },
    {
        "name": "stack-verify", "kind": "read", "supports_plan": False,
        "summary": "Verify artifact digest, parents, deltas and optional paired publication plan",
        "options": [
            {"name": "--artifact-dir", "type": "string", "required": True,
             "help": "Absolute prepared artifact directory"},
            {"name": "--artifact-sha256", "type": "string", "required": True,
             "help": "Expected digest saved from the preparation receipt"},
            {"name": "--pair-config-file", "type": "string",
             "help": "Absolute read-only t-git-stack-pairs/1 JSON; never publishes"},
        ],
    },
    {
        "name": "retain-source", "kind": "write", "supports_plan": True,
        "summary": "Preserve the exact original GitHub PR source while obtaining GitLab approval",
        "constraints": [
            "caller must separately check GitLab approval with canonical merge-mr",
            "creates only an absent source ref; never overwrites an occupied name",
            "same operation ID recovers an attempted create by readback only",
            "completed replay is a cached receipt, not a fresh remote observation",
        ],
        "options": [
            {"name": "--config", "type": "string", "required": True,
             "help": "Absolute t-git-retain-source/1 JSON file"},
            {"name": "--op-id", "type": "string", "required": True,
             "help": "Stable operation ID; reuse for recovery"},
            {"name": "--state-dir", "type": "string", "help": "Durable local operation journal"},
        ],
    },
    {
        "name": "stack-inspect", "kind": "read", "supports_plan": False,
        "summary": "Inspect explicit stack pins and optional linked private PR/MR identities",
        "options": [{"name": "--config", "type": "string", "required": True,
                     "help": "Absolute t-git-stack-config/1 JSON file"},
                    {"name": "--pair-config-file", "type": "string",
                     "help": "Absolute read-only t-git-stack-pairs/1 JSON"}],
    },
    {
        "name": "stack-prepare", "kind": "local", "supports_plan": True,
        "summary": "Prepare a selected rebase or squash in an independent local Git artifact",
        "constraints": [
            "exact parent/head pins and explicit selected branches/commits are required",
            "source refs, index and worktree are never rewritten",
            "artifact does not publish PRs/MRs; a separate owner route must verify remote leases",
        ],
        "options": [
            {"name": "--config", "type": "string", "required": True,
             "help": "Absolute t-git-stack-config/1 JSON file"},
            {"name": "--artifact-dir", "type": "string",
             "help": "New independent artifact directory; required without --plan"},
        ],
    },
    {
        "name": "compare",
        "kind": "read",
        "supports_plan": False,
        "summary": "Reconcile one linked private GitHub PR and one corporate GitLab MR read-only",
        "constraints": [
            "pairing comes from the existing private mirror mapping, never from titles",
            "GitHub is read with gh on Dell; GitLab is read with t-gitlab through Lenovo",
        ],
        "options": [
            {"name": "--github-pr", "type": "string", "required": True,
             "help": "Full private GitHub PR URL"},
            {"name": "--gitlab-mr", "type": "string", "required": True,
             "help": "Full corporate GitLab MR URL"},
            {"name": "--mapping-file", "type": "string", "required": True,
             "help": "mirror-mapping/1 JSON that pairs the repositories"},
            {"name": "--repo", "type": "string",
             "help": "Optional local mirror holding both heads for commit order"},
            *PASSTHROUGH_OPTIONS,
        ],
    },
    {
        "name": "deliver",
        "kind": "write",
        "supports_plan": True,
        "summary": "Prepare the corporate base, transfer only, or import and push a branch",
        "constraints": [
            "intent is explicit: base | transfer | branch",
            "branch intent requires 'push' in authorize; transfer requires 'import' and refuses push",
            "transfer needs a separate anchor_repo at the base SHA",
            "never creates or edits a merge request",
        ],
        "options": [
            {"name": "--config", "type": "string", "required": True,
             "help": "t-git-deliver-config/1 JSON with explicit intent and target"},
        ],
    },
    {
        "name": "deps-restore",
        "kind": "write",
        "supports_plan": True,
        "summary": "Restore exact npm lockfile dependencies from Lenovo and prove them offline",
        "constraints": [
            "exactly one Lenovo source: npm_cache or source_dir",
            "offline proof uses npm ci --offline in a disposable copy",
        ],
        "options": [
            {"name": "--config", "type": "string", "required": True,
             "help": "t-git-deps-config/1 JSON with the owned cache and signed route"},
            {"name": "--verify-only", "type": "boolean",
             "help": "Only prove the worktree lockfile offline in a disposable copy"},
        ],
    },
    {
        "name": "eval",
        "kind": "local",
        "supports_plan": False,
        "summary": "Run offline agent-eval scenarios and save comparable metrics (not CI)",
        "options": [
            {"name": "--baseline", "type": "string",
             "help": "Prior metrics JSON/JSONL to compare against"},
            {"name": "--metrics-out", "type": "string",
             "help": "JSONL path to append comparable metrics"},
        ],
    },
    {
        "name": "workflows",
        "kind": "local",
        "supports_plan": False,
        "summary": "Show structured end-to-end examples for reconcile, delivery, and dependencies",
        "options": [],
    },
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
