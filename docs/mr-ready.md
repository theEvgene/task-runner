# Existing MR Ready run

Use this Dell → Lenovo scenario for one explicit request to prepare an
existing GitLab merge request for review. It invokes the owner-provided
external `gitlab-mr-flow` `mr_ready_run.py` on Lenovo (there is no native
task-runner runner; the client directory below is owner-provided per run,
never resolved from another agent checkout) and
returns its bound Ready/blocker receipt through the existing signed queue.

This route does not transfer a branch, create a Draft MR, merge, or introduce
another GitLab client. History preparation, current-head pipeline checks,
bounded failed-job retry, and the Ready write are all owned by
`mr_ready_run.py` and happen within the single submitted user request.

For a **single** Ready/Draft toggle (`t-gitlab set-draft --ready|--draft`)
without full history/gate preparation, or for single CI inspection/retry
(`overview`, `job-log`, `job-retry`) and MR review/rebase operations, route first
to `skills/t-gitlab/SKILL.md` (`docs/t-gitlab.md` + `scripts/t-gitlab.py`). Keep
branch transfer/publish in `docs/dell-lan.md` / `docs/dell-lan-standalone.md`,
strict SHA+profile verdicts in `docs/pipeline-observer.md`, and private GitHub
mirroring in `docs/mirror-mr.md` (`skills/mirror-mr/SKILL.md`).

## Build and submit on Dell

All Lenovo paths below are absolute paths as seen on Lenovo. The checkout must
already contain the MR source branch, and `--lenovo-client-dir` is the
owner-provided `gitlab-mr-flow/scripts` directory on Lenovo.

```text
python scripts/mr_ready/request.py \
  --mr-url <existing full MR URL> \
  --python <Lenovo Python> \
  --lenovo-client-dir <gitlab-mr-flow scripts dir> \
  --lenovo-checkout <existing source checkout> \
  --type feat --key <Jira key> --subject <short Russian subject> \
  --scope "src/**" [--scope "tests/**"] \
  [--profile <Lenovo required-check profile>] \
  [--description-file <Lenovo description file>] \
  [--previous-head <40-char SHA>] [--max-retries 0|1|2] \
  --request-file <request.json> --command-file <command.txt>
```

Inspect the request, then submit `command.txt` with the standard signed bridge:

```text
python scripts/lan_bridge/lan_bridge.py submit \
  --queue <queue-dir> --key-file <key-path> [--key-format raw|base64] \
  --command-file <command.txt> --cwd <Lenovo checkout> \
  --dialect powershell \
  --timeout 600 --max-output 262144 \
  --receipt-script-path <request.json receipt_script_path>
```

This route's writer emits no target expectation, so the job stays
`unverified-target`: do not derive `--expected-cwd` from the documented
`--cwd`.

The command file contains the worker-supported explicit
`powershell.exe -NoProfile -NonInteractive -Command` launcher. The signed job
is the authorization boundary: `--dialect powershell` must be present, and
`--receipt-script-path` must be
the absolute `receipt_script_path` emitted in `request.json`; readback opens
that authenticated job, unwraps the supported launcher, and compares the
actual inner Python script argv to the sealed path before trusting stdout.
Jobs without both authenticated bindings fail closed. Retry is capped by
`--max-retries`, and there is no background watcher. Do not resubmit while a
write outcome is unknown.

## Read the result on Dell

```text
python scripts/mr_ready/readback.py \
  --queue <queue-dir> --key-file <key-path> [--key-format raw|base64] \
  --job-id <job-id> --expected-mr-url <same full MR URL> \
  --bridge-dir scripts/lan_bridge [--receipt-out <receipt.json>]
```

Outcomes:

| Verdict    | Meaning                                                                                           | Exit |
| ---------- | ------------------------------------------------------------------------------------------------- | ---- |
| `ready`    | Ready is confirmed for the receipt's MR, head SHA, target branch/SHA, and passed current-SHA gate | 0    |
| `blocked`  | The MR remains Draft; `reason`, `detail`, and `next_action` identify the stop                     | 1    |
| `mismatch` | MR identity, SHA binding, schema, or Ready evidence is inconsistent                               | 1    |
| `unknown`  | Timeout/truncation, runner failure, unreadable result, or an ambiguous write outcome              | 3    |

If preparation rewrites history, the runner returns `prepared_new_head` and
the readback stays `blocked`: publish that new SHA through the separately
authorized normal publication flow, then run this scenario again. Old
pipeline evidence cannot confirm the new head.

For `unknown`, re-fetch the same immutable job id on the same 30 s /
10-minute watch per `docs/lan-bridge.md` "Observation rule" (short expiry is
unknown) and reconcile the live MR
before any new write. A receipt such as `publish_landed_unconfirmed` is never
reported as confirmed Ready even when readback suggests the write may have
landed.

## Local checks

```text
python -m unittest discover -s tests/mr_ready -v
node scripts/check-file-tokens.mjs  # with the changed files staged
node scripts/check-file-tokens.mjs --base <base-SHA> --head <head-SHA>  # final range contents before review
```

The `--base/--head` line is the pre-review gate for the whole range (scope
and report boundary in `docs/agents/file-token-guard.md`). The guard can
also be run directly outside this route; that bypass stays possible for a
quick local check but skips this route's other gates.
