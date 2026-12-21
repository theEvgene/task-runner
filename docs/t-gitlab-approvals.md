# GitLab approval authorization and recovery

Use [t-gitlab](t-gitlab.md) for all agent-facing commands. This document describes the Lenovo-side approval evidence, submission, and recovery contract.

## Read actual approvers

For the corporate GitLab host, the actual current-SHA approvers come from the DevPlatform MR resource on Lenovo (Spirit access token via `dp auth print-token`, Bearer header, no redirects). The client verifies the separate DevPlatform MR GET `lastCommitSha` and each approval's `Approval.sha`, and projects only the approval user's `preferredUsername` and dynamic DevPlatform user UUID (`id`). An unavailable/changed snapshot is reported as unknown rather than an empty list. A 401 permits one noninteractive refresh and retry; other permission failures stop. Native `/approval_state` remains a separate required-rule signal; explicit `merge-mr` does not acquire a new local approval veto. Non-corporate GitLab hosts retain native REST behavior.

A successful empty collection means no current-SHA approvals; malformed records, permission or transport errors and a different HEAD are not empty collections. Never log the Spirit token or the unprojected response. `approval_evidence.approvers` and `mr.approved_by` expose the same verified current-SHA names on the corporate host.

## Submit an approval via Spirit

Corporate `approve` submits **only** through the Lenovo-side Spirit POST to

`https://devplatform.tcsbank.ru/api/v2/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}/approvals`

with this JSON body:

```json
{
  "kind": "Approval",
  "attributes": {
    "sha": "<verified full SHA>",
    "user": {
      "kind": "Reference",
      "resourceKind": "User",
      "identifier": { "name": "id", "value": "<dynamic confirmed active DevPlatform UUID>" }
    }
  }
}
```

Never send the native GitLab `POST /projects/:id/merge_requests/:iid/approve` on the corporate host, and never fall back to it or any other mutation route after a DevPlatform failure. The body's user identifier is the **dynamic** UUID resolved from the confirmed active DevPlatform account (`devplatform.resolve_actor_id(client, actor)`), not a hardcoded value, GitLab numeric user ID, or cached identity from another account. The low-level submission helper is `devplatform.post_approval(client, project, iid, expected_sha, actor_id)`.

Before POST, confirm the active Lenovo GitLab account, the reviewed `--expected-sha`, and the original actor's DevPlatform UUID. Persist the original actor identity and reviewed SHA in the operation record before submitting. If the MR head moved, stop before POST and return both `expected_sha` and `observed_sha` with a ready `diff` action.

### Verification after POST

Neither HTTP `201` nor GitLab's `approved_by` field confirms the approval. Confirmation requires all of:

1. DevPlatform readback from a separate MR GET whose `lastCommitSha` equals the verified full SHA;
2. a matching `Approval` whose `sha` equals that head and whose user has both the original actor's `preferredUsername` and confirmed DevPlatform UUID (`id`);
3. a fresh GitLab MR HEAD recheck that still equals the verified full SHA.

A missing actor, wrong username or wrong ID, different head, or unavailable snapshot leaves the result unverified/unknown (`approve_readback_missing`, `approve_readback_unavailable`, or `approve_identity_unavailable` as appropriate), never success.

## Recovery and idempotency

Corporate `approve` persists the original username, DevPlatform UUID, and reviewed SHA before POST. Recovery reads evidence; it never blindly repeats the POST.

- Use `status --op-id <OP_ID>` or `resume --op-id <OP_ID>` after an interrupted or uncertain call (exit `3`/`5` or unknown readback).
- `resume` verifies the exact original username **and** UUID on DevPlatform and rechecks GitLab HEAD. A changed login or missing original identity cannot confirm another user's approval; missing identity leaves the operation unconfirmed without reading or writing.
- An uncertain POST is confirmed only when the full post-POST verification above succeeds. If the original approval is already observed on the expected SHA, reconciliation records verified success without submitting again.
- If readback is unavailable, mismatched, or still unobserved, the outcome remains unknown. Do not infer success from the currently logged-in account, HTTP `201`, or GitLab `approved_by`, and do not repeat the approval mutation from a guessed new operation.
- `--plan` remains offline and never posts or reads live credentials.

## Installed route and limitations

Run approvals through the installed skill route on Dell, which resolves the installed `task-runner` checkout and executes `scripts/t-gitlab.py` through the signed LAN bridge on Lenovo:

```cmd
"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd" approve --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>
```

PowerShell callers can use `skills/t-gitlab/scripts/resolve.ps1` with the same arguments. Corporate approval writes always execute on Lenovo where `dp auth print-token` lives; Dell never handles Spirit tokens and must not bypass the bridge with a native GitLab or local fallback.

Limitations:

- DevPlatform tenant/repository mapping requires exactly two project path segments. Nested-group paths are unverified and refused (`devplatform_project_unsupported`); they are never guessed or sent to a fallback endpoint.
- Approval submission requires a valid Spirit authorization on Lenovo. A 401 permits one noninteractive refresh/retry; 403 and other permission failures stop.
- The Spirit token, unprojected responses, and DevPlatform body/headers are never logged.
- Native `/approval_state` remains a separate GitLab required-rule signal. Approval does not merge; explicit `merge-mr` keeps the native GitLab merge endpoint.
- Automated tests and agent evals use offline doubles only. Do not perform live approval operations in worker verification, and never target MR `!697`.
