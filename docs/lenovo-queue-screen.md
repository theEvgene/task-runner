# Lenovo queue/worker screen (read-only)

> Agent entry. Use ONLY this scenario when: the operator wants to watch the
> existing signed queue and launcher roles without typing PowerShell reads.
> Do NOT use it for: stopping/restarting the worker (issue #170, not built),
> claim recovery (`docs/lenovo-job-recovery.md`), queue diagnosis
> (`docs/runbook.md`), or any live-queue debugging without owner consent.

One local screen, refreshed automatically, over the EXISTING queue and the
launcher state dir. Read-only: it never publishes, seals, deletes, kills,
retries, recovers or sends anything.

## Open it (one command on Lenovo)

Double-click `scripts\lenovo_worker\Show-Queue.bat` (optional first arg: an
alternate config path; default
`%LOCALAPPDATA%\task-runner\lenovo-worker.json`, the same file the launcher
uses). Or run directly:

```powershell
python scripts\lenovo_worker\queue_screen.py --config "$env:LOCALAPPDATA\task-runner\lenovo-worker.json"
```

Useful flags: `--interval 5` (watch refresh seconds, 1..300),
`--recent 10` (recent results shown, 0..50), `--once` (single snapshot),
`--json` (machine-readable snapshot), or explicit
`--queue/--key-file/--key-format/--state-dir` instead of `--config`.
Stop the watch with Ctrl+C (the queue is untouched). Exit `0` = screen shown
(even with connection lost: the loss itself is the result);
exit `1` = unexpected screen error (the watch aborts; the queue is untouched);
exit `2` = refused (bad config/key/args: nothing verifiable).

## What the states mean

| Screen state                                   | Meaning                                                                                                          | Next step                               |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| `waiting` (active)                             | signed lease holds the job: ownership, NOT liveness                                                              | re-read the SAME id; never resubmit it  |
| `start UNCONFIRMED` / owner not observed alive | active job whose execution cannot be proven                                                                      | treat as unknown, never as success      |
| `unknown` (pending)                            | signed request, no lease, no verified result                                                                     | re-read the SAME id; never resubmit     |
| `refused`                                      | file present but unverifiable: not evidence of anything                                                          | ask the queue owner for the sealed file |
| `finished <outcome>`                           | MAC-verified terminal result only (`success`, `worker_failure`, `worker_timeout`, `truncated`, `unknown_status`) | consume it, or re-run as a NEW id       |
| `connection: lost`                             | queue dirs unreadable: nothing below is health evidence                                                          | check path/mount                        |
| worker/cleaner `up`                            | pid alive with a matching command line                                                                           | none                                    |
| worker/cleaner `stopped`                       | no record, or a provably dead pid (stale record)                                                                 | start via the launcher if needed        |
| worker/cleaner `unknown`                       | ambiguous record, foreign command, or unprovable command line                                                    | verify, then remove that state file     |

Missing data is never shown as healthy. Two lease-held jobs are listed
side by side (the existing one-or-two-active bound); a third waits.
The counters classify each observed ID once: active (verified lease),
pending/unknown (no verified lease or terminal result), finished (verified
result), or refused (unverifiable request/result). In JSON, pending and unknown
are two names for the same group. The Refused section lists every refused ID;
--recent limits only the verified results shown, not the counters or refusals.
Only the watched queue path, job ids, states, counts and timings appear on
the screen or in `--json` — no command text, working directory, output, file
content, key, password or host name.

No automatic recovery, no retries, no telemetry: unconfirmed jobs stay
unconfirmed until the worker seals a signed result or the manual recovery
flow settles them.

## Local verification (fixtures, no network, no live queue)

```text
<python> -m unittest discover -s tests/lenovo_worker -p test_queue_screen.py -v
<python> -m unittest discover -s tests/lenovo_worker -p test_queue_screen_entry.py -v
<python> -m unittest discover -s tests/affected_tests -p test_queue_screen_selection.py -v
node scripts/check-file-tokens.mjs
```

For shared worker/bridge changes, use the repository's affected-test selector
and execute its exact `test_files`; the screen-only command above does not
expand to the full worker suite.

The static entry fixture verifies launcher and index wiring without starting a
worker. The selector regression verifies exact selection of the static and
runtime test files, with no unrelated neighboring tests. The screen
fixture depends only on signed queue inputs, not on worker launch or
cleaner fixtures; launcher-only edits do not select the screen tests.

Covers (in `tests/lenovo_worker/test_queue_screen.py`): pending-as-unknown,
active-as-waiting with unconfirmed start, two active jobs with confirmed
starts bound to the exact job/claim, dead owner staying unknown, verified success/failure/timeout
outcomes, unverifiable-result refusal, connection loss on a missing queue,
stale pid as stopped, CLI `--once` output with privacy, and bad-key refusal.

Manual Lenovo acceptance (owner-controlled isolated queue only; not run by
this agent):

1. Record the deployed checkout SHA and the isolated queue configuration.
   Use fixture jobs/results under a disposable key and queue; do not corrupt
   or modify a live queue to create these examples.
2. Run Show-Queue.bat with that config. Observe at least two refreshes; verify
   pending/unknown, two lease-held jobs with unconfirmed/confirmed starts,
   verified success/failure/timeout and a refused envelope. Compare the summary
   and Refused section to the same observations from queue_screen.py --once
   --json. Repeat with --recent 0: counts and refused IDs must stay the same.
3. Stop with Ctrl+C; verify exit 0 and that the screen did not modify the
   isolated queue. Record commands, observed counts, exit, revision and any
   discrepancy in issue #169. Do not mark the manual criterion passed until
   this evidence is collected.
