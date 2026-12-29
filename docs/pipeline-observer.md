# Pipeline observer

Read-only Dell â†’ Lenovo pipeline check for one MR and one SHA through the
existing signed queue. Use only this scenario when the question is
"is this MR green for this SHA" from a host that cannot reach GitLab.

## Trigger

Use this scenario â€” and only this scenario â€” when all of these hold:

- you are on the GitLab-unreachable side (Dell) and need a verified
  pipeline verdict for a known MR URL and source SHA;
- the existing signed queue and its standard client are available;
- no push, retry, rebase, MR edit, or network change is requested.

Anything else belongs to a different scenario: general CI status (`overview`),
failed job trace reads (`job-log`), failed job retries (`job-retry`),
strict SHA + profile verdicts (`t-gitlab pipeline-verify`), and MR
review/Ready/rebase operations belong to `skills/t-gitlab/SKILL.md`
(`docs/t-gitlab.md` + `scripts/t-gitlab.py`) first; branch transfer/publish belongs to
`docs/dell-lan.md` / `docs/dell-lan-standalone.md`; private GitHub mirroring
belongs to `docs/mirror-mr.md` (`skills/mirror-mr/SKILL.md`).

Preferred strict verdict: on Lenovo (GitLab-reachable side), run

```text
t-gitlab pipeline-verify --url <MR_URL> --expected-sha <sha> --profile-file <required-checks.json>
```

which reuses the same strict gate (`scripts/pipeline_observer/gate.py`)
through the t-gitlab transport with no legacy client.

## Required inputs

- Full canonical MR URL, e.g. `https://<host>/<group>/<project>/-/merge_requests/<iid>`.
- Expected 40-char lowercase source SHA.
- Required-check profile JSON (`pipeline-observer-checks/1`) with
  at least one entry in `required_jobs` or `required_child_pipelines`
  (empty profiles are refused: strict `passed` must confirm a
  mandatory check).
- Owner-provided absolute Lenovo paths: interpreter, flow dir
  (`<checkout>/scripts/pipeline_observer`, holds `probe.py`), and
  checkout. Live GitLab reads use the t-gitlab transport on Lenovo
  (`dp glab api`); there is no gitlab-mr-flow client dir and no
  `--lenovo-client-dir`/`--client-dir`.
- Queue dir + key file outside any repository (key via `--key-file` only).

## Exact commands

Dell builds the request (no network, no key):

```text
python scripts/pipeline_observer/request.py \
  --mr-url <MR URL> --expected-sha <sha> \
  --profile-file <Dell profile JSON> --stage-dir <Dell staging directory> \
  --profile <staged profile as spelled on Lenovo> \
  --python <absolute Lenovo interpreter> \
  --lenovo-skill-dir <absolute task-runner checkout on Lenovo> \
  --lenovo-checkout <absolute Lenovo checkout> \
  --request-file <request.json> --command-file <command.txt>
```

The command file holds one PowerShell line (`& '...' '...'`:
single-quoted, apostrophes doubled, so `$`, backticks, and spaces
stay literal). Submit it with the existing signed bridge client (`&`
is required: a line starting with a quoted path is not an invocation
without it). This route's writer emits no target expectation, so the job's
working directory stays `unverified-target`, never verified. Then verify:

```text
python scripts/pipeline_observer/readback.py \
  --queue <queue-dir> --key-file <key-path> [--key-format raw|base64] \
  --job-id <job-id> \
  --expected-mr-url <MR URL> --expected-sha <sha> \
  --bridge-dir <existing bridge scripts dir> \
  [--receipt-out <receipt.json>]
```

Lenovo runs the single probed command from the request
(`probe.py --url â€¦ --profile â€¦ --expected-sha â€¦`, live reads via the
t-gitlab transport).

## Outcomes

| Readback verdict                                                                            | Meaning                                                                                                                         | Exit |
| ------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | ---- |
| `passed`                                                                                    | strict gate passed for this SHA (every required check green)                                                                    | 0    |
| `failed` / `missing_required_check` / `pending` / `canceled` / `skipped` / `policy_blocked` | terminal or waiting state, carried with evidence; never `passed`                                                                | 1    |
| `mismatch`                                                                                  | wrong MR/SHA, bad MAC/kind/ID, unreadable success stdout, or inconsistency (e.g. `passed` with no pipeline/SHA)                 | 1    |
| `unknown`                                                                                   | timeout, truncation, untrusted status/exit, unreadable failure stdout, or SHA-less non-passed receipt (e.g. Lenovo-side outage) | 3    |

`unknown` keeps the slot: re-fetch the same job id on the same 30 s /
10-minute watch per `docs/lan-bridge.md` "Observation rule" (short expiry is
unknown) and reconcile before
any new job id. A moved MR head invalidates the receipt; re-probe the
new head. Parallel calls must use separate request/command/receipt files.

## Boundaries

- Read-only: GET reads only; no retries, pushes, rebases, or MR writes.
- One SHA: the receipt binds MR URL + SHA + pipeline ID + status.
- Strict `passed` needs every declared required check; a green parent
  with a missing required child is never `passed`. The pipeline ID is
  required only for `passed`; `pending` with no pipeline yet is carried
  as `pending`.
- MR binding uses canonical form, so a trailing slash or `/diffs`
  suffix on the expected URL still binds.
- A `diagnosis` (with a `stop`/diagnose decision) is attached only
  when a concrete failed job is pinned; waiting states carry no
  diagnosis. A bare child-pipeline failure pins no job ID, so no
  trace is read for it. Trace reads use the failed job's own project.
- Key stays with the standard client; never printed or stored in receipts.
- Fixture tests are local only and never live evidence; live runs need
  separate authorization.

## Local verification

For receipt validation alone, run the readback fixtures from the repository root.

```text
python -m unittest discover -s tests/pipeline_observer -p test_readback.py -v
```

For other changes, select the affected fixtures in the same directory.
Use `test_probe.py` for pipeline verdicts, `test_worker.py` for request
staging and synthetic queue scenarios, and `test_cli_e2e.py` for CLI and
bridge integration. Include all affected files when contracts overlap.

After staging changes, run the [file token guard](agents/file-token-guard.md).
Use its diff scope for the complete branch before publication.

```text
node scripts/check-file-tokens.mjs --exclude 'package-lock.json'
```
