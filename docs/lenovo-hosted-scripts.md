# Lenovo-hosted scripts over the signed LAN bridge

Dell-started agents use the installed `t-jira` launcher for Jira; it relays
`read-fields`, writes, `status`, and `resume` through the existing signed
Lenovo worker route while Jira settings stay Lenovo-local. DCO has no dedicated
wrapper: run `scripts/dco-feature-flags.mjs` with the generic transport below.
Both reuse `scripts/lan_bridge/lan_bridge.py` (`submit`/`fetch`) and
`scripts/lan_bridge/get.py` exactly as `docs/lan-bridge.md` states. Local
execution stays intact: use a skill's local command when its credentials
already live on the calling host.

Use `t-jira` for Jira and `scripts/dco-feature-flags.mjs` for DCO. DCO runs on
Lenovo; the t-jira launcher relays Jira there from Dell. The Dell entry reads
the shared signed bridge settings and runs the installed launcher on Lenovo; see
[t-jira](t-jira.md). The commands below stay the lower-level transport for DCO
and for explicit manual Jira runs.

## Jira through the installed launcher (Dell)

The installed launcher is the Dell entry; by default it selects the signed
bridge regardless of inherited Jira credentials and keeps the original `--op-id` across
plan/confirm/status/resume. Use it directly, for example:

```powershell
$link = Get-Item (Join-Path $env:USERPROFILE '.agents\skills\t-jira') -Force -ErrorAction Stop
& (Join-Path $link.FullName 'scripts\resolve.ps1') read-fields --issue LEL-1234 --fields summary,status
& (Join-Path $link.FullName 'scripts\resolve.ps1') create-subtask --op-id <OP_ID> --parent LEL-1234 --file <dell-path>\subtasks.json
& (Join-Path $link.FullName 'scripts\resolve.ps1') confirm --op-id <OP_ID> --digest <DIGEST>
```

A bridge wait expiry is `Unknown` (exit `1`) with the original job id: re-read
the same-id job with `--job-id <32hex>`, or use `status` then `resume` with the
original operation ID. Never submit a second write while the outcome is unknown.


## Lenovo-side identities (owner-provided, never invented)

- Lenovo task-runner checkout: `Documents\repositories\task-runner` under the
  Lenovo user profile. Resolve on Lenovo only:
  `Join-Path ([Environment]::GetFolderPath('UserProfile')) 'Documents\repositories\task-runner'`.
  Never send `%USERPROFILE%`, `$env:...`, or a username; pass the expanded
  absolute path per run. The Jira CLI is
  `<checkout>\scripts\t-jira.mjs`; the DCO CLI is
  `<checkout>\scripts\dco-feature-flags.mjs` (thin entry to the installed
  skill runtime). Verify both files exist on Lenovo before submitting.
- Lenovo `node` executable: absolute path on Lenovo, discovered on Lenovo.
  The bridge `submit --cwd` for every run in this doc is the Lenovo checkout
  (or the installed skill directory that holds the same runtime); DCO
  `--plan`/`--state` paths are separate Lenovo-local file arguments, not the
  cwd.
- Jira production session cookies are loaded automatically from the verified
  Lenovo owner-provided local file on every network invocation; inherited
  `JIRA_SESSION_COOKIE` is ignored. Lenovo-only environment credentials are
  same-session `JIRA_ATL_TOKEN` for `assign` and `DCO_TEST_ACCESS_TOKEN` /
  `DCO_PRODUCTION_ACCESS_TOKEN` (or shared `DCO_ACCESS_TOKEN` fallback). The
  CLIs accept no credential flags and write no credential files. Never place a
  token in argv, a command file, a plan, a receipt, or the queue. The
  owner-provided Lenovo cookie-file location and its local process-only loading
  rule live in `docs/jira-protocol.md` (`Lenovo owner-provided cookie file`);
  this doc keeps no second copy.
- Every Jira CLI invocation requires `NODE_USE_SYSTEM_CA=1` in the Lenovo
  worker process environment inherited by Node. Verify it is present there
  before submitting; setting it only in the Dell process does not propagate
  it through the queue. Keep TLS certificate verification enabled.

## Dell-side command construction (generic transport only)

Build one Lenovo argv, render it once for the `powershell` dialect, write the
UTF-8 command file locally, and submit that file. The quoting follows the
checked-in generic renderer `scripts/dell_lan/shell_command.py`
(`build_for_transport`): each part single-quoted (`'` doubled), joined as
`& <parts>`, wrapped once as
`powershell.exe -NoProfile -NonInteractive -Command "<program>"`.

- Safe inline argv: issue keys (`LEL-N`), `add`/`remove`, numeric ids,
  64-hex digests, `l-loans`/`finance-front`, and file paths without `"`, `$`,
  backtick, or `%` (the `docs/lan-bridge.md` interpolation rule). Unicode
  without `"`, control characters, or newlines is safe inside single quotes.
- Refusals (fail closed before submit): NUL/CR/LF in any part, `"` in any
  part under the `powershell` transport, `%`/`!`/`"` under `cmd`. The
  `powershell` dialect is mandatory here; there is no `cmd` form in this doc.
- Use file-backed inputs where command help declares them. Keep staged files
  on the existing LAN share, and use their Lenovo-side absolute paths.
  For Jira values that cannot be represented safely in the rendered command,
  prepare the inputs and run the CLI on Lenovo.

Jira examples (Lenovo argv before transport rendering):

```text
<node-on-lenovo> <checkout>\scripts\t-jira.mjs read-fields --issue LEL-1234 --fields summary,status
<node-on-lenovo> <checkout>\scripts\t-jira.mjs create-subtask --op-id <OP_ID> --parent LEL-1234 --file <lenovo-share-path>\subtasks.json
<node-on-lenovo> <checkout>\scripts\t-jira.mjs confirm --op-id <OP_ID> --digest <DIGEST>
```

Set `NODE_USE_SYSTEM_CA=1` in the Lenovo Node environment and use the session
described in [Jira session inputs](jira-protocol.md#session-inputs).

DCO example (plan bytes staged to the share first, then referenced on Lenovo;
state stays Lenovo-local, see below):

```text
<node-on-lenovo> <checkout>\scripts\dco-feature-flags.mjs plan --application l-loans --key <key> --description-file <lenovo-share-path>\dco-desc.txt --out <lenovo-plan-path>
<node-on-lenovo> <checkout>\scripts\dco-feature-flags.mjs apply --plan <lenovo-plan-path> --state <lenovo-state-path>
```

Submit and observe with the standard client (`<queue>`, `<key-file>`,
and `--dialect powershell` placeholders):

```text
python scripts/lan_bridge/lan_bridge.py submit --queue <queue-dir> --key-file <key-path> \
  --command-file <command-file> --cwd <lenovo-checkout> --timeout <seconds> --max-output <bytes> \
  --dialect powershell
  (Execution cap: --timeout is at most 600 s; already-signed jobs above it clamp to 600 from spawn.)
python scripts/lan_bridge/lan_bridge.py fetch --queue <queue-dir> --key-file <key-path> --id <JOBID>
python scripts/lan_bridge/get.py --queue <queue-dir> --key-file <key-path> --id <JOBID>
```

Recovery is same-id only (`fetch`/`get.py` with the same JOBID); a second
submit while the outcome is unknown is a new id, never a retry.

## Acceptance (transport first, receipt authoritative)

1. Verify the signed result for the submitted JOBID and check for timeout or
   truncation before interpreting stdout.
2. Jira reads report completeness. Jira write plans return
   `AwaitingConfirmation`; submit `confirm --op-id <OP_ID> --digest <DIGEST>`
   only after checking the plan. A successful write returns `Completed` with
   readback. See [t-jira](t-jira.md) for recovery by operation ID and audience
   limits on returned fields. A truncated or interrupted write result calls
   for fetching the original JOBID, then `status` and `resume` with the
   original operation ID as needed.
3. DCO `apply` without confirmation performs preflight. Use the same plan and
   state paths for readback and recovery. Follow the [DCO receipt
   contract](dco-feature-flags.md) for confirmation and renewed confirmation,
   and reconcile ambiguous results before any repeat mutation.

## DCO same-host files

`--plan` and `--state` are Lenovo-local absolute paths on the same Lenovo
host: the state lock is host-local and the plan digest binds the run. Dell
never passes Dell-local paths. Stage plan bytes via the LAN share (or
regenerate with `plan` on Lenovo), keep plan and state in one Lenovo
directory outside any checkout, and pass the already approved digest with
`--confirm` only in the invocation that may create. The state file is
operational history, not authorization; a foreign-host or malformed lock
fails closed and is never deleted manually.

## Boundaries

- One command per job, one cwd, bounded output; small return files only via
  `--return-file`. The queue carries commands and digests, never tokens,
  cookies, captures, or trust material.
- No live Jira or DCO mutation is performed by the fixture suite. Live runs
  need explicit per-action authorization on top of the bridge's queue/key
  ownership.
- Username-free: public files carry no Lenovo username, only the
  `Documents\repositories\task-runner` suffix resolved on Lenovo.
