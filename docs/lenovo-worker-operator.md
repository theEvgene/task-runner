# Lenovo queue-set operator (#220)

> Start the configured local workers or explicitly force-stop their owned
> process trees. No live Lenovo acceptance is required for the offline tests.
> For a read-only screen use the existing queue-screen route (#169).
> This does not implement screen stop/restart (#170).

## Setup and entry

Use 64-bit Windows Python and a clean, attached Git checkout of task-runner.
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

~~~text
python scripts/lenovo_worker/worker_operator.py start --config <absolute-config>
python scripts/lenovo_worker/worker_operator.py stop --config <absolute-config>
python scripts/lenovo_worker/worker_operator.py --help
~~~

## Start and revision evidence

Start verifies its own Git root, attached branch and clean checkout. An
optional absolute local rolloutMarker points to a successful existing
two-host-rollout-host/1 receipt or two-host-dual-host/1 receipt. Without an
explicit path, the newest sibling rollout-*.receipt.json or
dual-rollout-*.receipt.json is used; equal timestamps refuse. A present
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

Each new role is created suspended, placed in its own kill-on-close Windows
Job Object using the existing containment helper, and receives one
non-inheritable duplicated job handle. A local exclusive PID record binds
the exact command/binding, process creation time, job handle and revision
before resume. Keep state files private. Stop opens the recorded process,
verifies its creation identity, executable and exact argv, duplicates the
job handle and verifies root membership and containment limits. It terminates
only that proven job, including nested child job objects, and checks that no
members remain. No taskkill fallback, kill by marker/PID, global process scan
or weakening of worker job ownership. Windows containment limitations refuse.
A stale checkout does not prevent Stop from stopping its own verified roles.
If a role is unproven, Stop skips/refuses it and continues with the other roles.
A busy lock refuses the affected roles; other independently locked states
still stop. With an incomplete-start marker, Stop may proceed only when the
live recorded role and its Job Object pass all normal ownership checks.
Start still refuses: identity alone does not establish that the role resumed.
After verified empty-job readback, Stop removes the marker before the matching
PID record under the state lock; if marker cleanup fails, the PID record and
confirmed termination evidence are retained in a partial receipt.
Missing, stale, mismatched or unobservable roles with a marker still refuse. A confirmed log-open/CreateProcess
failure before a child exists removes only the newly created starting marker
under the state lock, so the operator can correct the path and retry. Any
post-spawn ambiguity retains that marker for the established recovery
procedure, not deletion or takeover of an unproven owner.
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

~~~text
python -m unittest discover -s tests/lenovo_worker -p test_worker_operator.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_windows.py -v
python -m unittest discover -s tests/lenovo_worker -p test_operator_record_lifecycle.py -v
python -m unittest discover -s tests/lenovo_worker -p test_worker_operator_entry.py -v
python -m unittest discover -s tests/affected_tests -p test_worker_operator_selection.py -v
~~~

The orchestration fixtures exercise real Git, config, legacy preflight and
signed queue readback with a process-boundary double. Native Windows tests
exercise actual suspended processes, nested Job Objects and foreign-identity
refusal, plus independent real workers on disposable queues. They are
skipped on non-Windows; never replace the native containment gate to get a
pass. Run the existing affected-test selector for the final base/head range
and the file-token guard; preserve applicable legacy launcher consumers.
