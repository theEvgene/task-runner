# GitLab approval authorization and recovery

Use [t-gitlab](t-gitlab.md) for all agent-facing commands. This document describes the Lenovo-side approval evidence and recovery contract.

## Read actual approvers

For the corporate GitLab host, the actual current-SHA approvers come from the DevPlatform MR resource on Lenovo (Spirit access token via `dp auth print-token`, Bearer header, no redirects). The client verifies the resource head and each approval SHA, projects usernames only, and reports an unavailable/changed snapshot as unknown rather than an empty list. A 401 permits one noninteractive refresh and retry; other permission failures stop. Nested-group tenant mapping is not verified and is refused. Native `/approval_state` remains a separate required-rule signal; explicit `merge-mr` does not acquire a new local approval veto. Non-corporate GitLab hosts retain native REST behavior.

A successful empty collection means no current-SHA approvals; malformed records, permission or transport errors and a different HEAD are not empty collections. Never log the Spirit token or the unprojected response. `approval_evidence.approvers` and `mr.approved_by` expose the same verified current-SHA names on the corporate host.

## Submit and recover an approval

Corporate `approve` persists the original username and reviewed SHA before POST. `resume` verifies that exact username on DevPlatform and rechecks GitLab HEAD; a changed login or missing original identity cannot confirm another user's approval. Never repeat the original POST on unknown readback.

Use `status --op-id <OP_ID>` or `resume --op-id <OP_ID>` for an interrupted approval. Missing original identity or an unreadable snapshot leaves the operation unconfirmed; do not infer success from the currently logged-in account. The existing native GitLab merge endpoint remains authoritative for explicit merge operations.
