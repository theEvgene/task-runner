# Lenovo queue-set operator (#220)

> Start the configured local workers or explicitly force-stop their owned
> process trees. No live Lenovo acceptance is required for the offline tests.
> For a read-only screen use the existing queue-screen route (#169).
> This does not implement screen stop/restart (#170).

## Live Lenovo Infosec constraint (#223)

On live corporate Lenovo hosts, Kaspersky reports `HEUR:Trojan.Multi.Agent.c`.
During the #223 cutover, do not write to the Windows Registry, do not register
Task Scheduler restart tasks on live Lenovo hosts, and do not redirect
`worker_operator.py stop`/`start` logs to `%TEMP%` through
`cmd.exe /c ... > %TEMP%\...`. Use the explicit operator shortcuts
`2 - Stop Worker` -> `1 - Start Worker` instead. A host reboot alone does not
start workers (autostart is disabled): after a reboot, click `1 - Start Worker`
and verify live status with `3 - Queue Status`.

## Setup and entry

Use 64-bit Python on Windows 10/11 (or Server 2016 or later) and a clean,
attached Git checkout of task-runner.
Copy `scripts/lenovo_worker/config.queues.example.json` to the local
`%LOCALAPPDATA%/task-runner/lenovo-worker.json`. Keep the actual config, key
files, credentials and state outside the checkout and all shared queues.
Keep them under the operator's existing local account permissions.
Use the normal SMB mapping/credential procedure, not new credentials in a
command. The example contains placeholder paths only.

The schema `lenovo-worker-queues/1` has common sharedDir, trashDir, smb,
python (optional, defaults to the current interpreter), workerCwd (optional,
defaults to the launcher checkout), workerPoll and cleanerInterval.
`queues` contains primary and optionally secondary; each has its own queueDir,
keyFile, keyFormat and stateDir. Common fields can be overridden per queue.
Do not place queues inside each other or reuse keys or state directories.
Queue-local reservations remain independent: do not send conflicting write
footprints to the two queues. For a common share use the same path spelling,
trashDir, cleanerInterval and workerCwd; the primary owns its one cleaner.
Two distinct shares get two cleaners. Do not mix multiple configs over
the same share or change paths/config underneath running roles.

The existing single-queue config is accepted as primary. A legacy workerDir
is ignored by the new operator; the worker and cleaner always come from the
operator's own checkout. Legacy custom workerCommand/cleanerCommand and marker
overrides remain available only through the old Launch-Worker/launch.py, not
through the force-stop route. Stop old roles through their established owner
procedure before migrating; the new operator refuses live legacy PID records
without a verifiable managed Job Object rather than killing by PID. No
service, admin escalation, installer or autostart is introduced.

Double-click `scripts/lenovo_worker/Start-Worker.bat` or
`scripts/lenovo_worker/Stop-Worker.bat`. Optional first argument is the absolute
local config file. Both wrappers wait 5 seconds on exit 0 and keep the console
open on error; Stop never asks for confirmation before terminating.
For automation, run the underlying noninteractive CLI (no pause):

```text
python scripts/lenovo_worker/worker_operator.py start --config <absolute-config>
python scripts/lenovo_worker/worker_operator.py stop --config <absolute-config>
python scripts/lenovo_worker/worker_operator.py --help
```

## Start and revision evidence

Start verifies its own Git root, attached branch and clean checkout. An
optional absolute local rolloutMarker points to a successful existing
two-host-rollout-host/1 receipt or two-host-dual-host/1 receipt. Without an
explicit path, the newest sibling `rollout-*.receipt.json` or
`dual-rollout-*.receipt.json` is used; equal timestamps refuse. A present
receipt must bind checkout, branch, HEAD, target SHA, success and clean state.
An absent marker is reported as absent, never as proof of latest origin/main.
No fetch, checkout, reset or rollout is performed. A stale/detached/dirty
checkout refuses before spawn.

All queues use the existing launcher preflight and role identities. Start
acquires the existing per-state launch locks in a stable order, inspects all
roles, then starts independent worker processes and at most one cleaner per
share. A matching live managed role on the same revision is adopted, not
duplicated. Ambiguous roles block new starts. Before ready, under the same
locks, Start re-observes every role's process identity and revision and the
shared cleaner's owner. An absent, changed or unverified role is marked
refused in the receipt; the overall result is partial/exit 2. This is a
point-in-time role observation, not a guarantee of continued job health.
Do not claim atomic cross-queue start. Start uses the current checkout code
paths, not a pinned workerDir.

Start, Stop and the legacy launcher in this checkout share one state-lock
implementation. A persistent local .launch.guard file is OS-locked for
the entire critical section (automatically released on process exit).
Recover an existing .launch.lock only when its intact owner record and a
native PID check prove that the owner exited or is absent. Live, malformed,
unobservable or possibly reused owner identities refuse; file age is not
proof. Start/Stop do not wait behind another owner. Never delete the guard
file or mix unguarded older launcher revisions against the same state.

## Force stop and receipt

Each new role is created suspended **inside** its unique kill-on-close
Windows Job Object using the native creation-time job-list attribute.
Only the standard input/output handles are inherited. Before creation, an
atomic starting journal binds the fresh job name to the command and config.
Before transferring a non-inheritable job handle to the role, an atomic
pending PID record binds its creation identity. The completed record adds
the transferred handle before the primary thread is resumed. Keep state
files private. The old managed role record format is still supported.
Stop verifies the exact process creation identity, executable and argv,
duplicates the recorded job handle, and verifies membership and job limits.
It terminates only the proven job and verifies that no members remain,
including nested jobs. No PID-only kill, taskkill fallback, global process
scan or weakening of worker job ownership. Unsupported containment refuses.
A stale checkout does not prevent Stop from stopping its verified roles.
If a role is unproven, Stop skips/refuses it and continues with other roles.
A busy lock refuses the affected roles; other independently locked states
still stop.

Under the state lock a matching new-format starting journal can be retired
with its matching pending PID record if the named job is absent or observed
empty. Before PID publication only the launcher holds the kill-on-close
job handle, so abrupt launcher death cannot leave an uncontained role.
A live pending record without the transferred handle permits Stop only
after the normal identity and containment checks against the matching named
job, which must contain exactly the suspended root. An interrupted resume
with a completed record still permits verified Stop, not adoption by Start.
Unobservable jobs, mismatched records, legacy incomplete markers without
verified live roles, and nonempty jobs without matching PID identities
refuse. Confirmed empty-job recovery retires a pending PID before its
journal, so a crash during cleanup remains recoverable. For a completed
record, verified Stop retains the record if marker cleanup fails.
A log-open failure creates no journal; a creation refusal with observed
empty fresh job removes the journal, allowing retry. Uncertain failures
retain recovery evidence. No unverified process is terminated.
After the verified job is empty, Stop retires its matching PID record under
the state lock. A repeated Stop reports not-recorded (no PID is consulted);
Start can create a fresh role even when the OS has reused the old PID.
Stop also retires the unchanged, matching managed PID record when native
observation establishes that its root has already exited or is absent.
It does not kill a PID or claim empty Job Object readback in that branch.
An unmanaged/mismatched record or unobservable process still refuses.
If retirement fails after root exit, the role returns partial/exit 2 with
a typed cleanup reason, no killed PIDs and terminationConfirmed=false.
If record retirement fails or the record changed after verified empty job
readback, the role reports partial with terminationConfirmed=true, the
observed killedPids retained, and a typed reason (role-record-changed or
role-record-retirement-unavailable). The overall receipt is partial/exit 2;
other roles and signed queue readback still proceed. No mismatched record is
deleted, and an unconfirmed termination never gains this evidence.

Stdout is one JSON object, schema lenovo-worker-operator/1. Start reports
revision (short SHA also on stderr), queue/role statuses and PIDs. Stop
reports killedPids (observed pre-termination job members, with empty job
readback; an individual may have exited concurrently), not-recorded,
already-stopped or refused roles. It then reads the canonical signed queue
status for retained claims per queue. ownedUnknown contains original IDs
with verified claims and no verified result; unverifiedClaims identifies
unproven evidence. If queue/key access is unavailable, ownedUnknown is null,
not an empty success. Process stop is independent of share access. A stopped
process is not a terminal job result. Never seal a synthetic result, remove
a claim, retry a job or settle an unknown job through this operator.
Use the existing same-ID recovery procedure.

Exit 0 = ready/stopped, exit 2 = refused/partial. Review reason and each role
and queue in the current receipt. No raw commands, keys, passwords, sessions
or output are printed in the operator receipt. Logs of the existing worker
and cleaner remain in the configured local state directory.

## Offline verification on Dell

Use disposable queue dirs, fixtureLocalDir SMB fixture and ephemeral keys.
No real Lenovo, remote share or credentials:

```text
python -m unittest discover -s tests/lenovo_worker -p test_worker_operator.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_windows.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_record_lifecycle.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_spawn.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_spawn_crash.py -v
python -m unittest discover -s tests/lenovo_worker -p test_worker_operator_entry.py -v
python -m unittest discover -s tests/affected_tests -p test_worker_operator_selection.py -v
```

The orchestration fixtures exercise real Git, config, legacy preflight and
signed queue readback with a process-boundary double. Native Windows tests
exercise actual suspended processes, nested Job Objects and foreign-identity
refusal, abrupt launcher exit before PID publication and during handle
handoff, plus independent real workers on disposable queues. They are
skipped on non-Windows; never replace the native containment gate to get a
pass. Run the existing affected-test selector for the final base/head range
and the file-token guard; preserve applicable legacy launcher consumers.

## Desktop installation and rollout integration

The supported Desktop\\Worker folder contains the three Latin-named Start,
Stop and Queue Status links. Use [the installer and restart workflow](lenovo-worker-desktop.md).
A dedicated current-revision marker is checked before historical rollout
receipts; a scheduled restart uses this same noninteractive operator.

### Offline startup measurement

On Windows the worker arms a filename notification before each batch. A change
in jobs can end the idle wait early, including a change during the scan. The
worker still scans and authenticates normally. The configured poll remains the
timeout and the fallback for unavailable notifications. Temporary files can
cause extra scans. A busy batch still has to finish.

From the checkout root run `python -I tests/lenovo_worker/bench_jira_start.py 3`.
For the baseline run the same benchmark by absolute path with the working
directory set to an extracted `git archive efc2d59c scripts`. It uses local
temporary queues, a synthetic key, a two-second poll and one monotonic clock.
The real bridge read command publishes a job. The fixture replaces its command
with `echo {}` before process creation. The child response is synthetic and
the benchmark does not assess Jira results.

| Consecutive boundaries | Baseline median ms | Updated median ms |
| --- | ---: | ---: |
| Before Node launch to first observed jobs JSON | 2799 | 2349 |
| Observed job to claim publish return | 682 | 26 |
| Claim publish return to start publish return | 57 | 41 |

The observer sleeps 1 ms between scans and scheduling can delay detection.
Claim to start includes child creation, Windows containment, claim readback
and signed start publication before resume. Payload timestamps precede
publication. Process setup timing includes the start callback, so adding it
to claim-to-start would double count work. Three samples per version are
illustrative. Cache state, poll phase, process startup and filesystem load
vary. These measurements exclude SMB and cannot predict live savings.
