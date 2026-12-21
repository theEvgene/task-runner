# GitLab approval authorization and recovery

Use [t-gitlab](t-gitlab.md) for all agent-facing commands. This document describes the Lenovo-side approval evidence, submission, and recovery contract.

## Read actual approvers

For the corporate GitLab host, the actual current-SHA approvers come from the DevPlatform MR resource on Lenovo (Spirit access token via `dp auth print-token`, Bearer header, no redirects). The client verifies the separate DevPlatform MR GET `lastCommitSha` and each approval's `Approval.sha`, and projects only that same `Approval` record's own user `preferredUsername` and dynamic DevPlatform user UUID. A record missing its own UUID is not completed from another approval record (including a stale approval at an older SHA). An unavailable/changed snapshot is reported as unknown rather than an empty list. A 401 permits one noninteractive refresh and retry; other permission failures stop. Native `/approval_state` remains a separate required-rule signal; explicit `merge-mr` does not acquire a new local approval veto.

A successful empty collection means no current-SHA approvals; malformed records, permission or transport errors and a different HEAD are not empty collections. Never log the Spirit token or the unprojected response. `approval_evidence.approvers` and `mr.approved_by` expose the same verified current-SHA names on the corporate host.

## Submit an approval via Spirit

Approval is supported only on the verified corporate GitLab host. Unsupported hosts are blocked, with no native approval route or fallback, including for `--plan` and recovery. `approve` submits **only** through the Lenovo-side Spirit POST to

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

Never send native GitLab `POST /projects/:id/merge_requests/:iid/approve` for any host, and never fall back to it or any other mutation route after a DevPlatform failure. The body's user identifier is the **dynamic** UUID resolved from the confirmed active account, not a hardcoded value, GitLab numeric user ID, or cached identity from another account; there are no separate public helper entry points for identity resolution or approval submission.

### Verified identity lookup

Identity is confirmed through two read-only lookups on Lenovo:

1. GitLab `GET /user` identifies the active account and its username.
2. The pinned DevPlatform MR GET locates the `User` resource whose `attributes.preferredUsername` matches that active username, and derives its UUID from the last segment of `self` or from `attributes.id`.

Exactly one UUID must be established. This lookup is initial identity discovery and expected-UUID binding only; it is not proof that the actor approved any SHA. A missing UUID or conflicting candidates from `self` and `attributes.id` blocks the operation before POST; never guess a UUID, use another MR resource as fallback, or retry a POST to resolve identity. Before POST, also confirm the reviewed `--expected-sha` matches the MR head; if the MR moved, stop before POST and return both `expected_sha` and `observed_sha` with a ready `diff` action. Persist the original actor identity, UUID, and reviewed SHA in the operation record before submitting.

### Verification after POST

Neither HTTP `201` nor GitLab's `approved_by` field confirms the approval. Confirmation requires all of:

1. DevPlatform readback from a separate MR GET whose `lastCommitSha` equals the verified full SHA;
2. **one and the same `Approval` record** whose own `sha` equals that head **and** whose own `user` carries both the original actor's `preferredUsername` and the confirmed DevPlatform UUID;
3. a fresh GitLab MR HEAD recheck that still equals the verified full SHA.

Only that single record may prove SHA, name, and UUID together; fields from different approval records must never be combined. A stale approval at another SHA (for example an old approval by the same actor with a valid UUID) never proves the current head, and a current-SHA approval missing its own UUID is not made valid by another record or by initial identity discovery. A missing actor, wrong username or wrong ID, different head, or unavailable snapshot leaves the result unverified/unknown (`approve_readback_missing`, `approve_readback_unavailable`, or `approve_identity_unavailable` as appropriate), never success.

## Recovery and idempotency

Approval persists the original username, DevPlatform UUID, and reviewed SHA before POST. Recovery reads evidence only; it never retries the POST on any host, including after an uncertain outcome.

- Use `status --op-id <OP_ID>` or `resume --op-id <OP_ID>` after an interrupted or uncertain call (exit `3`/`5` or unknown readback).
- `resume` verifies the exact original username **and** UUID from the same single `Approval` record at the expected SHA via the pinned DevPlatform MR GET, and rechecks GitLab HEAD; initial identity discovery and stale approvals at other SHAs never substitute for that record. A changed login, missing UUID, or conflicting UUID cannot confirm another user's approval; missing identity leaves the operation unconfirmed without reading or writing, and there is no other-MR fallback.
- An uncertain POST is confirmed only when the full post-POST verification above succeeds. If the original approval is already observed on the expected SHA, reconciliation records verified success without submitting again.
- If readback is unavailable, mismatched, or still unobserved, the outcome remains unknown. Do not infer success from the currently logged-in account, HTTP `201`, or GitLab `approved_by`, and never repeat the approval mutation.
- `--plan` remains offline and never posts or reads live credentials, but it also blocks unsupported hosts instead of offering a native fallback.

## Installed route and limitations

Run approvals through the installed skill route on Dell, which resolves the installed `task-runner` checkout and executes `scripts/t-gitlab.py` through the signed LAN bridge on Lenovo:

```cmd
"%USERPROFILE%\.agents\skills\t-gitlab\t-gitlab.cmd" approve --url <MR_URL> --expected-sha <SHA> --op-id <OP_ID>
```

PowerShell callers can use `skills/t-gitlab/scripts/resolve.ps1` with the same arguments. Approval operations always execute on Lenovo where `dp auth print-token` lives; Dell never handles Spirit tokens and must not bypass the bridge with a native GitLab or local fallback.

Limitations:

- DevPlatform tenant/repository mapping requires exactly two project path segments. Nested-group paths are unverified and refused (`devplatform_project_unsupported`); they are never guessed or sent to a fallback endpoint.
- Approval submission requires valid Spirit authorization on Lenovo. Only GET requests may refresh credentials and retry after a 401. A 401 or 403 on POST stops submission without replaying the request.
- The Spirit token, unprojected responses, and DevPlatform body/headers are never logged.
- Native `/approval_state` remains a separate GitLab required-rule signal. Approval does not merge; explicit `merge-mr` keeps the native GitLab merge endpoint.
- Automated tests and agent evals use offline doubles only. Do not perform live approval operations in worker verification, and never target MR `!697`.
