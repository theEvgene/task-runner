export const MANAGED_SESSION_WORKFLOW = Object.freeze({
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
});

export function managedSessionCommands({ cmd, opt }) {
  return {
    doctor: cmd(
      "Verify the managed route binding, managed auth-check and a safe read",
      "read",
      {
        issue: opt(
          "LEL issue key for the safe read (default LEL-1)",
          "issue-key",
          {
            format: "LEL-<digits>",
          }
        ),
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
        issue: opt(
          "LEL issue key for the safe read (default LEL-1)",
          "issue-key",
          {
            format: "LEL-<digits>",
          }
        ),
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
        issue: opt(
          "LEL issue key for the safe read (default LEL-1)",
          "issue-key",
          {
            format: "LEL-<digits>",
          }
        ),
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
  };
}
