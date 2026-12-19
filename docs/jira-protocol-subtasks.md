# Jira protocol subtasks

See [Jira session inputs](jira-protocol.md#session-inputs) for credentials and TLS.

## Create an LEL subtask under an explicit parent

Subtask creation uses the Jira Server 8.20 REST create contract with live
create metadata, not the Quick Create form. The CLI first reads
`GET /rest/api/2/issue/createmeta?projectKeys=LEL&expand=projects.issuetypes.fields`,
selects the project-`LEL` subtask issue type declared there, and reads
the parent by key (`project`, `issuetype`) to prove it exists in `LEL`/`10848`
and is not itself a subtask. A subtask cannot have a child subtask. When live
metadata exposes exactly one subtask type, that type is used. When it exposes
more than one (for example `10340` and `10101`), the CLI stays fail-closed:
plan without `--issue-type-id` is rejected with the live type list and no
default is guessed.

Plan one subtask in a local PowerShell session on Lenovo:

```powershell
$env:NODE_USE_SYSTEM_CA = '1'
node scripts/t-jira.mjs create-subtask --op-id <OP_ID> --parent LEL-4122 `
  --issue-type-id 10101 --summary 'Fix validation edge case'
```

Supply additional required fields using the `--fields` JSON object declared
by current command help. Select the issue type explicitly when the live
metadata returns multiple choices.

The id is validated live: it must be a positive integer and match a
`subtask: true` entry for project `LEL`. Unknown, non-subtask, or malformed
ids are rejected before any write. The selected id is part of the confirmation
digest (`operation.issueTypeId`, `submission.subtaskType`) and of the
`Completed` readback (`readback.issueTypeId`); changing it invalidates a prior
confirmation.

When all required fields are present, the result is `AwaitingConfirmation`.
The digest binds the parent, live subtask type, submitted fields, and resolved
select values. Confirm with `t-jira confirm --op-id <OP_ID> --digest <DIGEST>`.
The CLI checks the live model again before submission.

After a confirmed write, `Completed` requires all of the following readback by
key-specific `GET /rest/api/2/issue/{key}`:

- the returned key resolves to project `LEL` / `10848`;
- its issue type id equals the live subtask type id selected at plan time;
- its `parent.key` equals the requested parent key;
- every submitted field is returned with the submitted value. Summary and
  Description are exact strings; structured custom fields must expose the
  submitted value, id, key, or name unambiguously;
- when the payload supplies `assignee`, the actual readback assignee login
  matches it exactly.

Fields absent from the live create metadata are rejected before writing.
Checklist and engineering-hour/time-estimate fields are prohibited in single
and batch creation payloads: obvious field ids are rejected offline, and
planning also rejects live create metadata whose id, name, label, key, or
schema matches checklist or engineering-hour/time-estimate patterns. This
guard runs before any creation POST; put checklist content in the description
instead.
For interruptions or an uncertain result, use `status` and `resume` with
the original operation ID. The CLI records an observed issue key and uses
it for readback. A verified `Completed` receipt proves the result.
