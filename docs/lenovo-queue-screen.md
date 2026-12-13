# Queue-Status — Lenovo queue/worker screen (read-only)

> Agent entry: observe one or both existing signed queues and launcher roles.
> Do NOT use it to start/stop/restart, retry, release ownership or recover jobs.
> Use the existing operator guide (lenovo-worker-operator.md) for start/stop,
> lenovo-job-recovery.md for owner-approved recovery and runbook.md for diagnosis.

## Open it

Double-click scripts\lenovo_worker\Queue-Status.bat (Show-Queue.bat remains
a compatibility entry to the same CLI). Both accept an optional first argument
for the absolute local config file; default is
%LOCALAPPDATA%\task-runner\lenovo-worker.json.

~~~powershell
python scripts\lenovo_worker\queue_screen.py --config "$env:LOCALAPPDATA\task-runner\lenovo-worker.json"
~~~

The unified lenovo-worker-queues/1 configuration from the worker operator
supplies primary and optional secondary queues, their separate keys and state
directories. The viewer reuses its pure config normalization, never maps a
share or starts a process. Do not mix single-queue override flags with a queue
set. An invalid config or unusable key refuses rather than trusting records.
Legacy config and explicit --queue/--key-file/--key-format/--state-dir still
work, including custom legacy role bindings. Do not place keys in the share.

Default text is one aligned Queue / Task ID / Status / Timestamp table.
--interval 5 sets the delay between refreshes (1..300 seconds, default 5;
scanning time also applies). The interactive VT console uses an alternate
screen with in-place refresh and restores the cursor/buffer on Ctrl+C;
Windows VT is enabled only on the current console and its prior mode restored.
If output is redirected or VT unavailable, show one plain snapshot and a
notice, never an appended stream of frames. --once explicitly prints a single
snapshot. --json is always one JSON observation. --recent 10 bounds the
recent finished jobs WITHOUT a release across both queues (0..50); all active,
pending, released and refused/unverified-release rows are retained. The table
may exceed a small terminal if the number of these rows is large.

The header reports the viewer checkout's observed local HEAD (or unknown),
not the deployed worker's revision or latest origin/main. Per-queue worker
and cleaner health reuses the established role identity observations.
For a common share primary owns the one cleaner; secondary displays that
cleaner's state as shared only when no live/ambiguous secondary cleaner
is observed. A missing or unreadable queue is labelled lost, not healthy.

## Evidence and timestamps

Every displayed task is identified by its queue label and 32-hex job ID.
Do not collapse identical IDs in independent queues. UTC timestamps use
the verified claimed_at, started_at, finished_at or released_at field
appropriate to the state; missing/invalid dates use file mtime (explicitly
labelled) or unknown. File times do not prove execution.

- Pending / unknown: no verified result or held lease. No execution claim.
- Claimed / start unconfirmed: a signed claim bound to the exact job; not
  execution liveness. A valid start additionally binds the generation, owner,
  job digest and resource set. A dead/unobserved owner is always labelled
  owner unconfirmed even with a valid start.
- Finished / outcome: independently MAC-verified terminal result only.
  Outcomes use the existing bridge classifier; unknown_status is not success.
- Released / outcome: verified result and authenticated release bound to
  the exact request and result envelope hashes, verified claim, generation,
  owner and resource set. It is not a second job or authorization to retry.
  Released rows are shown once, with release time and verified result outcome.
- Refused / unverified: unverifiable result/request/claim or orphan auxiliary
  evidence; release without verified result is never completion. If a
  result is verified independently but release is unverified, keep the
  terminal result and show release unverified, not Released.

Missing auxiliary folders in older queues are allowed; unreadable folders
produce connection lost. This is a read-only observation, not an atomic
snapshot of a changing queue. No mutation, telemetry, retries or recovery.

## Machine-readable compatibility and privacy

Legacy single-queue invocation keeps lenovo-queue-status/1, original queue,
connection, worker/cleaner, counts, active/pending/recent/refused fields,
and their outcome vocabulary. Additive timestamp/timestampSource fields,
released, releaseIssues and recentUnreleased arrays expose new evidence.
Legacy finished counts include released terminal results; legacy recent is
still bounded and includes them. The live table uses disjoint lists and
the global recent limit to avoid displaying a released result twice.
A queue-set config uses lenovo-queue-set-status/1 with revision and a queues
object keyed by logical names, containing those compatible snapshots.
A release issue does not erase independent verified result evidence.

Text never prints queue or config paths. Legacy JSON retains its existing
watched queue field. Neither format emits commands, working directories,
outputs, return-file contents, key bytes or secrets. Arbitrary timestamp,
owner and terminal-status strings are not echoed as display evidence.
Errors are sanitized; no raw exception message is printed.

Exit 0 = snapshot shown (including explicitly lost connection), exit 1 =
unexpected observation error, exit 2 = refused configuration/key/args.
Read the current observation, never infer job success from exit 0.

## Offline verification

~~~text
python -m unittest discover -s tests/lenovo_worker -p test_queue_screen.py -v
python -m unittest discover -s tests/lenovo_worker -p test_queue_table.py -v
python -m unittest discover -s tests/lenovo_worker -p test_queue_screen_entry.py -v
python -m unittest discover -s tests/affected_tests -p test_queue_screen_selection.py -v
~~~

Fixtures use isolated temporary queues, ephemeral keys, local Git and
terminal doubles; no Lenovo or corporate share access. The existing screen
tests retain single-queue and role proof coverage. New cases prove dual
rendering, release binding/negative cases, timestamp normalization and
mtime fallback, global limit, owner ambiguity, privacy, refresh/restore and
no queue writes. Static entry tests check both batch routes. The selector
regression checks direct runtime consumers, static entry consumers and
unrelated launcher exclusion. Run the existing full affected selector for
the exact PR range and the file token guard on the review checkout.

On a Dell Windows console, optionally run Queue-Status with the same
disposable fixture config to observe two refreshes and Ctrl+C. Do not use
a live queue to create these examples. No live Lenovo acceptance is
required for #221. This does not claim #169 manual acceptance has run.

## Desktop entry

Use the third shortcut, 3 - Queue Status, under Desktop\\Worker. See the
[three-shortcut installer](lenovo-worker-desktop.md); Queue Status remains
read-only, and never starts or stops a worker.
