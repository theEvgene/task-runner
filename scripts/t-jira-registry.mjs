export { validateCommandRequest } from "./t-jira-registry-normalize.mjs";

export const EXIT_CODES = Object.freeze({
  0: "Success (read, validate, plan, or completed write)",
  1: "Operational failure or non-success state (RUNTIME_ERROR, OPERATION_NOT_FOUND, CHUNK_NOT_FOUND, MissingRequiredFields, Stale, Unknown, Failed)",
  2: "Invalid request (unknown command/option, duplicate/missing value, type/constraint error, malformed file)",
  6: "Incomplete result (partial pagination, unobserved/malformed fields, or truncated search)",
});

export const WORKFLOWS = Object.freeze([
  {
    name: "managed-http-login",
    summary:
      "Local login setup and opt-in automatic HTTP session recovery on Lenovo",
    steps: [
      "Configure T_JIRA_HTTP_AUTH=managed and the approved local profile on Lenovo; optional otp binding enables automatic recovery after the first verified auth-login",
      "t-jira auth-login --mode lenovo-local",
      "t-jira auth-check --mode bridge",
      "On JIRA_AUTH_REQUIRED, restore login locally; for uncertain writes inspect status then resume the same op-id",
      "A pause recorded before this revision, with no active session, is recoverable once: t-jira auth-login --mode bridge --confirm-legacy-pause (or locally with the same flag)",
      "t-jira auth-close --mode lenovo-local",
    ],
    verification:
      "Login/check return verified=true only after a same-transport account read",
    recovery:
      "At most one on-demand automatic login per transport; auth-close and failed login pause renewal, while network/timeout failures do not permanently pause renewal. Never replay a mutation; inspect a retained login lock before another attempt",
  },
  {
    name: "discover-and-validate",
    summary:
      "Discover command schemas and validate inputs offline before JiraTransport or auth",
    steps: [
      "t-jira --help --json",
      "t-jira <command> --help --json",
      "t-jira validate --target-command <command> [options]",
    ],
    verification:
      "validate exits 0 with ok=true offline without JiraTransport or cookie",
    recovery:
      "On exit 2 (INVALID_REQUEST), follow next_actions[0].argv for command help",
  },
  {
    name: "read-and-chunk",
    summary:
      "Read fields, extract issue+parent, find siblings, or search issues and page chunks",
    steps: [
      "t-jira validate --issue <LEL-KEY> --fields summary,status,assignee",
      "t-jira read-fields --issue <LEL-KEY> --fields summary,status,assignee",
      "t-jira extract --issue <LEL-KEY>  # or search --instance jira3 --project LEL --terms '[\"term\"]'",
      "t-jira read-chunk --id <UUID> --offset <NEXT_OFFSET>",
    ],
    verification:
      "Verify completeness.comprehensive === true; exit 6 marks partial results",
    recovery:
      "On CHUNK_NOT_FOUND (exit 1), check chunk id; on exit 2, fix id/offset",
  },
  {
    name: "two-phase-write",
    summary:
      "Plan a write with --op-id, inspect AwaitingConfirmation + digest, then confirm once",
    steps: [
      "t-jira <comment|create-backlog-issue|create-subtask|ensure|transition|transition-to-status|assign|flag|edit> --op-id <OP_ID> ...",
      "Inspect state (AwaitingConfirmation) and digest; on MissingRequiredFields (exit 1), replan with a new --op-id",
      "t-jira confirm --op-id <OP_ID> --digest <CONFIRMATION>",
    ],
    verification:
      'confirm exits 0 only when state === "Completed" and readback confirms persistence',
    recovery:
      "Never replay blindly; on interruption or Unknown/Stale (exit 1), run status then resume",
  },
  {
    name: "ensure-issue-state",
    summary:
      "Idempotently ensure one issue's assignee and/or status in one two-phase operation",
    steps: [
      "t-jira ensure --op-id <OP_ID> --issue <LEL-KEY> [--assignee <LOGIN|me>] [--status <ID|NAME>]",
      "Already-satisfied targets are skipped; when both targets already hold, the receipt is Completed with writes: 0",
      "Otherwise inspect AwaitingConfirmation plus the resolved assignee and status route, then confirm once with the digest",
    ],
    verification:
      'confirm exits 0 only when state === "Completed"; readback proves the requested status and resolved assignee',
    recovery:
      "On Unknown/Stale run status then resume with the same op-id; resume reconciles readback and continues only unattempted steps without replaying an attempted assignment or transition",
  },
  {
    name: "edit-description-checklist",
    summary:
      "Discover editmeta and replace an issue description or clear checklist fields only when the instance reports them writable",
    steps: [
      "t-jira edit-meta --issue <LEL-KEY> [--checklist-field customfield_<digits>]",
      "t-jira edit --op-id <OP_ID> --issue <LEL-KEY> --expected-hash <HASH> (--description <TEXT> | --description-file <PATH>) [--clear-checklist customfield_<digits>]",
      "Inspect AwaitingConfirmation plus the fresh status/parent/hash, then confirm once with the digest",
      "t-jira confirm --op-id <OP_ID> --digest <CONFIRMATION>",
    ],
    verification:
      "Plan refuses a changed expected hash, a non-writable editmeta field, or a changed status/parent; confirm reads back the exact description and empty checklist",
    recovery:
      "status reports local state. On Unknown, resume reads Jira and completes only on an exact target and guard match without replaying the edit",
  },
  {
    name: "subtask-batch",
    summary:
      "Plan and confirm 1..50 subtasks under a non-subtask LEL parent with duplicate control",
    steps: [
      "Prepare UTF-8 JSON array file [{summary, description?, fields?}]",
      "t-jira create-subtask --op-id <OP_ID> --parent <LEL-KEY> --file <PATH> [--issue-type-id <ID>] [--allow-duplicate <SUMMARY>]",
      "t-jira confirm --op-id <OP_ID> --digest <CONFIRMATION>",
    ],
    verification:
      'All items report Created or AlreadyExists and state === "Completed" (exit 0)',
    recovery:
      "Ambiguous duplicates need --allow-duplicate; on interruption run status then resume",
  },
  {
    name: "interruption-recovery",
    summary:
      "Inspect persisted state and reconcile uncertain outcomes by readback without duplicate writes",
    steps: ["t-jira status --op-id <OP_ID>", "t-jira resume --op-id <OP_ID>"],
    verification:
      "resume exits 0 only when readback proves Completed; remains Unknown (exit 1) if unproven",
    recovery:
      "On Stale (exit 1), plan with a new --op-id; on OPERATION_NOT_FOUND (exit 1), plan first",
  },
  {
    name: "managed-session-diagnostics",
    summary:
      "Diagnose the managed Jira session through the configured route and plan safe recovery without changes",
    steps: [
      "t-jira doctor [--issue <LEL-KEY>]  # binding, auth-check and safe read; add --mode bridge from Dell",
      "t-jira readiness [--issue <LEL-KEY>]  # doctor plus definition-level standby readiness",
      "t-jira recover-session --plan [--issue <LEL-KEY>] [--op-id <OP_ID>]  # ordered safe actions only",
      "On AUTH_EXPIRED/AUTH_INTERACTION_REQUIRED, one operator login runs locally on Lenovo; then auth-check and repeat only the safe read",
      "On an uncertain write keep the original --op-id and run status then resume; never confirm again or replay the write",
    ],
    verification:
      "doctor exits 0 only when binding, auth-check (verified=true with expiresAt) and a comprehensive safe read succeed; readiness additionally requires definition-level readiness without claiming the broker is serving; recover-session --plan always exits 0 and changes no state",
    recovery:
      "Probes are read-only. Recovery from BROKER_NOT_RUNNING or WORKER_EPOCH_CHANGED is only an interactive local operator action on Lenovo through a pre-authorized mechanism; never start from Dell, a queue job, a worker job or a scheduler, never create a second broker or alter the profile, and never send login data through the queue",
  },
]);

const opt = (description, type, { required = false, ...rest } = {}) => ({
  description,
  type,
  required,
  ...rest,
});
const posInt = (description, extra = {}) =>
  opt(description, "positive-integer", { min: 1, ...extra });
const OP_ID = opt("Operation ID", "op-id", {
  required: true,
  format: "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
});
const ISSUE = opt("LEL issue key", "issue-key", {
  required: true,
  format: "LEL-<digits>",
});
const LOGIN = opt("Exact Jira login", "jira-login", {
  required: true,
  format: "^[a-z0-9._@-]+$/i",
});

function cmd(
  description,
  kind,
  options,
  { constraints = [], workflows = [], twoPhase = false } = {}
) {
  const entries = Object.entries(options);
  return {
    description,
    kind,
    two_phase: twoPhase,
    required_options: entries.filter(([, s]) => s.required).map(([k]) => k),
    optional_options: entries.filter(([, s]) => !s.required).map(([k]) => k),
    constraints,
    workflows,
    options,
  };
}

export const REGISTRY = Object.freeze({
  "auth-login": cmd(
    "Verify and save a managed HTTP login locally on Lenovo",
    "local",
    {
      "confirm-legacy-pause": opt(
        "Confirm the single-use recovery of a pre-upgrade OTP pause",
        "flag"
      ),
    },
    {
      constraints: [
        "Explicit Lenovo-local command; interactive unless approved otp binding configured; no credential arguments",
        "--mode bridge is allowed only with --confirm-legacy-pause and forwards no profile input",
        "Confirmed recovery needs a previously enrolled matching OTP profile paused before this revision, a positive lastIssuedAt and no active session in either local store; the single use is recorded before the provider and a replay is refused",
      ],
      workflows: ["managed-http-login"],
    }
  ),
  "auth-check": cmd(
    "Verify the current managed HTTP session using a safe read",
    "read",
    {},
    {
      workflows: ["managed-http-login"],
    }
  ),
  "auth-close": cmd(
    "Remove the local managed HTTP session",
    "local",
    {},
    {
      constraints: ["Lenovo-local only; no server-side logout claim"],
      workflows: ["managed-http-login"],
    }
  ),
  extract: cmd(
    "Extract issue and immediate parent",
    "read",
    {
      issue: ISSUE,
      "page-size": posInt("Comments page size", { default: 50 }),
      "max-pages": posInt("Maximum comment pages", { default: 100 }),
    },
    { workflows: ["read-and-chunk"] }
  ),
  siblings: cmd(
    "Find same-parent sibling subtasks for exact login",
    "read",
    {
      issue: ISSUE,
      assignee: LOGIN,
    },
    { workflows: ["read-and-chunk"] }
  ),
  "read-chunk": cmd(
    "Read bounded UTF-8 slice of a stored chunk",
    "local",
    {
      id: opt("Opaque UUIDv4 result ID", "uuid-v4", { required: true }),
      offset: opt("Non-negative UTF-8 byte offset", "non-negative-integer", {
        required: true,
        min: 0,
      }),
    },
    { workflows: ["read-and-chunk"] }
  ),
  comment: cmd(
    "Plan a public comment offline",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      fragments: opt("Local UTF-8 JSON fragments file", "json-file", {
        required: true,
      }),
    },
    {
      twoPhase: true,
      constraints: [
        'fragments: non-empty array of {type:"text",text} or {type:"link",label,url}',
      ],
      workflows: ["two-phase-write"],
    }
  ),
  "create-backlog-issue": cmd(
    "Plan an LEL Service backlog Epic",
    "write-plan",
    {
      "op-id": OP_ID,
      summary: opt("Epic summary", "non-empty-string", { required: true }),
      description: opt("Epic description", "string"),
      fields: opt("JSON object of scalar fields", "json-fields-object"),
    },
    {
      twoPhase: true,
      constraints: [
        "--fields must exclude project, issuetype, pid, atl_token, formToken",
        "checklist and engineering-hour estimate fields are prohibited",
      ],
      workflows: ["two-phase-write"],
    }
  ),
  "create-subtask": cmd(
    "Plan one LEL subtask or batch (1..50)",
    "write-plan",
    {
      "op-id": OP_ID,
      parent: opt("Parent LEL issue key", "issue-key", {
        required: true,
        format: "LEL-<digits>",
      }),
      "issue-type-id": posInt("Explicit LEL subtask issue type ID"),
      file: opt("Batch JSON array file (1..50 items)", "json-file"),
      summary: opt("Single subtask summary", "non-empty-string"),
      description: opt("Single subtask description", "string"),
      fields: opt(
        "JSON object of scalar fields (single mode only)",
        "json-fields-object"
      ),
      "allow-duplicate": opt(
        "Repeatable summary allowed to duplicate an existing child (--file mode)",
        "non-empty-string",
        { repeatable: true }
      ),
    },
    {
      twoPhase: true,
      constraints: [
        "exactly_one_of: --file | --summary",
        "mutually_exclusive: --file vs (--summary, --description, --fields)",
        "requires_file: --allow-duplicate requires --file",
        "--fields must exclude parent, project, issuetype",
        "checklist and engineering-hour estimate fields are prohibited in single and batch creation payloads",
      ],
      workflows: ["two-phase-write", "subtask-batch"],
    }
  ),
  ensure: cmd(
    "Plan idempotent assignee and/or status convergence for one issue",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      assignee: opt(
        "Exact Jira login or 'me' for the authenticated user",
        "jira-login-or-me"
      ),
      status: opt(
        "Target status ID or unambiguous status name",
        "status-target"
      ),
    },
    {
      twoPhase: true,
      constraints: [
        "at_least_one_of: --assignee | --status",
        "already-satisfied targets are skipped; no writes are planned when every target already holds",
        "--assignee me resolves the authenticated Jira login by read-only /rest/api/2/myself during planning",
        "confirmation digest binds the issue, resolved assignee, and status route; readback verifies the final assignee and status",
      ],
      workflows: [
        "two-phase-write",
        "ensure-issue-state",
        "interruption-recovery",
      ],
    }
  ),
  "transition-to-status": cmd(
    "Plan transition to a target status",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      status: opt(
        "Target status ID or name (numeric ID required with --via)",
        "status-target",
        { required: true }
      ),
      via: opt(
        "Comma-separated intermediate numeric status IDs",
        "numeric-id-list"
      ),
    },
    {
      twoPhase: true,
      constraints: ["--status must be positive numeric ID when --via is used"],
      workflows: ["two-phase-write"],
    }
  ),
  transition: cmd(
    "Plan single-step transition for confirmation",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      "transition-id": posInt("Numeric transition ID", { required: true }),
      "target-column": posInt("Numeric target column ID", { required: true }),
    },
    { twoPhase: true, workflows: ["two-phase-write"] }
  ),
  assign: cmd(
    "Plan issue assignment",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      assignee: LOGIN,
    },
    { twoPhase: true, workflows: ["two-phase-write"] }
  ),
  flag: cmd(
    "Plan flag change with comment",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      action: opt("Flag action", "string", {
        required: true,
        enum: ["add", "remove"],
      }),
      comment: opt("Required comment text", "non-empty-string", {
        required: true,
      }),
    },
    { twoPhase: true, workflows: ["two-phase-write"] }
  ),
  "edit-meta": cmd(
    "Discover issue editmeta, checklist candidates, and the current hash",
    "read",
    {
      issue: ISSUE,
      fields: opt(
        "Comma-separated editmeta field ids to report",
        "editmeta-field-list"
      ),
      "checklist-field": opt(
        "Repeatable checklist candidate included in the current hash",
        "custom-field-id",
        { repeatable: true }
      ),
    },
    { workflows: ["edit-description-checklist"] }
  ),
  edit: cmd(
    "Plan a targeted description replacement or checklist clear",
    "write-plan",
    {
      "op-id": OP_ID,
      issue: ISSUE,
      "expected-hash": opt(
        "SHA-256 of the description+checklist state observed by edit-meta",
        "sha256-hex",
        { required: true, format: "^[0-9a-fA-F]{64}$" }
      ),
      description: opt("Replacement description text", "string"),
      "description-file": opt(
        "Local UTF-8 replacement description file",
        "text-file"
      ),
      "clear-checklist": opt(
        "Repeatable checklist custom field to clear",
        "custom-field-id",
        { repeatable: true }
      ),
    },
    {
      twoPhase: true,
      constraints: [
        "mutually_exclusive: --description vs --description-file",
        "at_least_one_of: --description | --description-file | --clear-checklist",
        "checklist targets must be candidates discovered from editmeta",
        "requires writable `set` editmeta evidence for every target field",
        "confirmation digest binds the status/parent guard",
        "no assignment, summary, or arbitrary field edits",
      ],
      workflows: ["edit-description-checklist", "two-phase-write"],
    }
  ),
  confirm: cmd(
    "Confirm a planned write once by digest",
    "write-confirm",
    {
      "op-id": OP_ID,
      digest: opt("Confirmation digest from plan", "non-empty-string", {
        required: true,
      }),
    },
    { workflows: ["two-phase-write", "subtask-batch"] }
  ),
  resume: cmd(
    "Reconcile an Unknown operation by readback",
    "reconcile",
    {
      "op-id": OP_ID,
    },
    { workflows: ["interruption-recovery"] }
  ),
  status: cmd(
    "Read local persisted operation status",
    "local",
    {
      "op-id": OP_ID,
    },
    { workflows: ["interruption-recovery"] }
  ),
  validate: cmd(
    "Validate read-fields or any target command offline",
    "local",
    {
      "target-command": opt(
        "Target command (defaults to read-fields)",
        "command-name"
      ),
      issue: opt("LEL issue key (default read-fields mode)", "issue-key"),
      fields: opt(
        "Comma-separated fields (default read-fields mode)",
        "field-list"
      ),
    },
    {
      constraints: [
        "Without --target-command: validates read-fields (--issue, --fields) with legacy output",
        "With --target-command <cmd>: validates all options and constraints of <cmd> offline",
      ],
      workflows: ["discover-and-validate"],
    }
  ),
  "read-fields": cmd(
    "Read selected caller-visible fields",
    "read",
    {
      issue: ISSUE,
      fields: opt("Comma-separated fields", "field-list", {
        required: true,
        choices: [
          "summary",
          "status",
          "assignee",
          "flagged",
          "parent",
          "subtasks",
        ],
      }),
    },
    { workflows: ["read-and-chunk"] }
  ),
  search: cmd(
    "Search caller-visible issues",
    "read",
    {
      instance: opt("Jira instance", "string", {
        required: true,
        enum: ["jira3"],
      }),
      project: opt("Project key", "non-empty-string", { required: true }),
      terms: opt("JSON array of non-empty search terms", "json-string-array", {
        required: true,
      }),
      statuses: opt("JSON array of status names", "json-string-array", {
        default: ["New", "Discovery", "Analysis", "Analysis complete"],
      }),
      "include-description": opt("Include description", "boolean-string", {
        enum: ["true", "false"],
        default: "false",
      }),
      "page-size": opt("Page size (1..100)", "integer", {
        min: 1,
        max: 100,
        default: 20,
      }),
      "max-pages": opt("Max pages per term (1..100)", "integer", {
        min: 1,
        max: 100,
        default: 5,
      }),
    },
    { workflows: ["read-and-chunk"] }
  ),
  workflows: cmd(
    "Show workflow sequences, verification, and recovery rules",
    "local",
    {},
    { workflows: ["discover-and-validate"] }
  ),
  doctor: cmd(
    "Verify the managed route binding, managed auth-check and a safe read",
    "read",
    {
      issue: opt("LEL issue key for the safe read (default LEL-1)", "issue-key", {
        format: "LEL-<digits>",
      }),
    },
    {
      constraints: [
        "Read-only: probes the configured route and never writes bridge state, operation state or profile state",
        "Uses the configured managed Lenovo route with --mode bridge or the local managed profile on Lenovo",
        "Exits 0 only when binding, auth-check (verified=true) and a comprehensive safe read all succeed; rejects exit 124 or timed-out payloads even with success-looking stdout",
        "Emits machine-readable safe next_actions and operator_login metadata; 2FA is entered only in the Lenovo terminal",
      ],
      workflows: ["managed-session-diagnostics", "managed-http-login"],
    }
  ),
  readiness: cmd(
    "Report managed session readiness plus definition-level standby readiness",
    "read",
    {
      issue: opt("LEL issue key for the safe read (default LEL-1)", "issue-key", {
        format: "LEL-<digits>",
      }),
    },
    {
      constraints: [
        "Read-only: probes the managed route, auth-check and safe read without changing state",
        "Standby readiness is definition-level only; a registered task without a process is reported as definition_only and never as proof of serving",
        "Exits 0 only when the managed session and readiness checks are fully ready",
      ],
      workflows: ["managed-session-diagnostics", "managed-http-login"],
    }
  ),
  "recover-session": cmd(
    "Plan ordered safe recovery actions without changing any state",
    "plan",
    {
      plan: opt("Generate the read-only recovery plan (required)", "flag", {
        required: true,
      }),
      issue: opt("LEL issue key for the safe read (default LEL-1)", "issue-key", {
        format: "LEL-<digits>",
      }),
      "op-id": opt(
        "Original operation ID for safe status/resume next actions",
        "op-id",
        { format: "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$" }
      ),
    },
    {
      constraints: [
        "--plan is required; the command never executes recovery, starts a broker, alters a profile, sends login data or submits a write",
        "On an unknown write uses only status then resume with the original --op-id; no second confirmation or replay",
        "Standby recovery is only a local interactive operator step on Lenovo through a pre-authorized mechanism; otherwise it reports NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM",
        "Read-only probes do not write bridge, operation, profile or log state; exit 0 means the plan was produced, not that the session is healthy",
      ],
      workflows: ["managed-session-diagnostics", "interruption-recovery"],
    }
  ),
});
