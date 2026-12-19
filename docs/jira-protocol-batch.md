# Jira batch subtasks

Plan and confirm batch creation with [t-jira](t-jira.md) on Lenovo:

```text
t-jira create-subtask --op-id <OP_ID> --parent LEL-4122 --file <ABSOLUTE_BATCH_JSON_PATH>
t-jira confirm --op-id <OP_ID> --digest <DIGEST>
```

The UTF-8 input is an array of objects with required `summary` and optional
`description` and `fields`. Use command help for available issue type and
duplicate handling options. Batch `fields` reject prohibited checklist and
engineering-hour/time-estimate field ids while parsing the file, and planning
also rejects items whose fields match prohibited live create metadata before
any creation POST. If an item supplies `assignee`, verification requires the
actual readback assignee to match it. Inspect the plan before confirmation. On
interruption, use `status` and `resume` on the same operation ID to inspect
the journal and reconcile observed issue keys. See [single
subtask creation](jira-protocol-subtasks.md) for issue type and readback rules.
