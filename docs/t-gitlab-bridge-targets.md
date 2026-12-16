# Select one named signed bridge target

Use [t-gitlab](t-gitlab.md) for all agent-facing commands.

Use `--target secondary` to select a complete profile from the existing
`t-lan` configuration. Named selection uses explicit `--config`, then
`T_LAN_CONFIG`, then `~/.config/task-runner/lan-targets.json` when present,
otherwise `lan-bridge.json`. The name must be declared in `targets`, or match
an explicitly named flat profile. An unnamed legacy config cannot acquire an
arbitrary target name.

Example configuration, with different queues and keys:

```json
{
  "schema": "task-runner/lan-targets/1",
  "default_target": "primary",
  "targets": {
    "primary": {
      "queue_dir": "//lenovo/bridge-primary",
      "key_file": "C:/private/primary.key",
      "key_format": "raw",
      "lenovo_python": "C:/Python/python.exe",
      "lenovo_checkout": "C:/tools/task-runner",
      "shared_dell_dir": "//lenovo/share-primary",
      "shared_lenovo_dir": "C:/bridge/share-primary"
    },
    "secondary": {
      "queue_dir": "//lenovo/bridge-secondary",
      "key_file": "C:/private/secondary.key",
      "key_format": "base64",
      "lenovo_python": "C:/Python-secondary/python.exe",
      "lenovo_checkout": "C:/tools/task-runner-secondary",
      "shared_dell_dir": "//lenovo/share-secondary",
      "shared_lenovo_dir": "C:/bridge/share-secondary",
      "wait_seconds": 30,
      "poll_seconds": 1,
      "job_timeout_seconds": 120,
      "max_output_bytes": 65536
    }
  }
}
```

The canonical `t-lan` resolver owns profile aliases and defaults, including
`expected_cwd` as the effective Lenovo checkout/working directory. `t-gitlab`
selects queue, key path/format, Lenovo Python/checkout and shared mappings from
that single profile. Legacy `T_GITLAB_*` settings do not supplement it. An
explicit queue/key/format/Lenovo/shared override must match the selected route;
it cannot replace one field. Route paths must be absolute and contain no `..`
components, whose meaning can change across directory links. `--wait` and `--poll` may adjust bounded observation
without changing route identity. Key paths and key bytes are never included in
named-route output or conflict details.

After the standard `$py`/`$cli` bootstrap:

```powershell
& $py -X utf8 $cli overview --url <MR_URL> --target secondary --config C:/private/targets.json --plan
& $py -X utf8 $cli overview --url <MR_URL> --target secondary --config C:/private/targets.json --op-id secondary-overview-001
& $py -X utf8 $cli status --op-id secondary-overview-001
& $py -X utf8 $cli resume --op-id secondary-overview-001
```

Plan/validate resolve the profile and check explicit conflicts without loading
the signing key or publishing a job. Unknown targets and conflicting settings
return a typed error before signing, staging or queue publication. Named
selection applies to Dell `auto`/`bridge` mode; it is not passed to the Lenovo
worker's `lenovo-local` invocation.

On execution the existing GitLab journal records a private snapshot of the
resolved route before dispatch. Public results include `target`, `op_id` and
`job_id` when known. The journal keeps the GitLab request target separately;
the profile's `t-lan` state directory does not relocate the GitLab journal.
If the original call used `--state-dir`, retain it for status/resume.

After timeout, use the original operation ID. Status/resume restore its saved
queue and settings even if current defaults, environment or the source config
have changed or disappeared. They do not send the original command again.
An explicitly different target/queue/key/format/cwd/Lenovo route is rejected,
including for completed operations, and leaves the saved operation unchanged.
An explicit `--config` on recovery is checked against the saved route; omit it
to recover from the snapshot. A legacy operation without a saved named route
cannot be reassigned to a new target.

The same selection governs `apply-commit` source/import/publication and the
share used by `read-chunk`. Both continue to use their existing owners and
signed transport. Calls without `--target` or a saved named route retain the
previous manual configuration contract.
