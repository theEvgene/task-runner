# Lenovo Desktop Worker and rollout restart (#222)

Use the canonical local checkout of task-runner, not an installed copy of a
launcher script. Run from an interactive Windows account that owns the
configured workers. Install or refresh the Desktop shortcuts independently:

    python scripts/lenovo_worker/desktop_worker.py

The installer obtains the current Windows Desktop through the Shell API.
It creates exactly these three links in Desktop\\Worker:

| Shortcut             | Target in this checkout                |
| -------------------- | -------------------------------------- |
| 1 - Start Worker.lnk | scripts/lenovo_worker/Start-Worker.bat |
| 2 - Stop Worker.lnk  | scripts/lenovo_worker/Stop-Worker.bat  |
| 3 - Queue Status.lnk | scripts/lenovo_worker/Queue-Status.bat |

All three have an empty argument string and the canonical local checkout
as Start in (WorkingDirectory). It reads actual Shell Link TargetPath,
Arguments and WorkingDirectory; a name alone never proves ownership.
It immediately removes only recognized worker launcher links bound to this
checkout or an independently identified checkout with the same Git origin.
Literal invocations via the known cmd.exe or the running Python interpreter
are recognized; arbitrary argument substrings, missing/unprovable checkouts,
foreign and unreadable Desktop links are preserved. Foreign/unverified
contents inside Worker refuse before mutation. The installer does not execute
links. Do not edit the managed folder or run competing installers concurrently.

Stdout is one lenovo-worker-shortcuts/1 receipt: state, reason, created,
updated, unchanged, deleted (relative names). Verified means actual readback
of all three links and exactly three folder entries; refused/partial exits 2.
Repeated verified installation makes no changes. No credentials in argv.

## Live Lenovo Infosec constraint (#223)

On live corporate Lenovo hosts, Kaspersky reports `HEUR:Trojan.Multi.Agent.c`
for persistence-like patterns (Registry writes, Task Scheduler restart tasks,
and `cmd.exe /c ... > %TEMP%\...` log redirection).

For the `#223` live Lenovo cutover, **explicitly exclude** the
`--worker-handoff` / Task Scheduler restart procedure in the section below:
because step 4 registers a Task Scheduler action, running it violates this
constraint even if you also stop/start manually. Stop before invoking any
`--worker-handoff` or Task Scheduler registration unless an Infosec-approved
non-scheduled update mechanism is agreed first.

Post-reboot startup on live Lenovo stays strictly operator-driven (no
autostart): after reboot, manually verify the canonical Lenovo checkout is on
`main` at the target SHA (for example via `git branch --show-current` and
`git rev-parse HEAD`), click `1 - Start Worker` (starts configured queues and
validates `<checkout-parent>/task-runner.worker-revision.json` when present),
verify live status with `3 - Queue Status`, and use `2 - Stop Worker` for
immediate shutdown. Latest Lenovo rollouts via `apply-host.mjs` (even without `--worker-handoff`)
update `<checkout-parent>/task-runner.worker-revision.json` with the
`lenovo-worker-revision/1` marker automatically after ownership and readback
verification, while `--receipt` writes a separate `two-host-rollout-host/1`
host receipt. If `1 - Start Worker` ever refuses with `rollout-stale`, rerun
`apply-host.mjs` for the verified `origin/main` SHA (`--is-latest true --host-label lenovo`
with a separate `--receipt` file) rather than overwriting the marker file
manually. Do not pass a `lenovo-worker-revision/1` marker path as `--receipt`
(the default sibling path is refused, and `--receipt` must remain a separate
host receipt file). If an older rollout previously wrote an owned
`two-host-rollout-host/1` Lenovo receipt for the same checkout at the marker
path, both `apply-host.mjs` and `rollout_handoff.py` migrate it cleanly to
`lenovo-worker-revision/1` on the next verified latest rollout. For a custom
`rolloutMarker`, keep `--receipt` separate and update it via a configured
handoff, or unset `rolloutMarker` to use the default
`task-runner.worker-revision.json`.

## Latest Lenovo rollout handoff

The existing latest request builders include a fresh --worker-handoff nonce
in the signed command. Run the existing two-host rollout, with expected-cwd
bound to the canonical Lenovo checkout. Pinned older revisions, Dell, and
legacy direct apply-host calls without a handoff do not restart workers.
For the first deployment of #222 to an older checkout whose apply-host cannot
parse the new flag, use the pre-#222 request builder for the ordinary verified
update, then a new latest rollout at the installed revision with the new
builder. Do not modify the signed command after submission.

After verified main/HEAD/origin/main, clean state and skills readback (and
after BOTH repositories for a dual rollout), the Lenovo step:

1. Finds the exact signed pending rollout job, its bound claim and start
   evidence in the configured queue set using the request nonce and target.
2. Writes and reads back the stable sibling <checkout-name>.worker-revision.json
   (schema lenovo-worker-revision/1, canonical checkout, SHA, main and clean).
   If a local explicit rolloutMarker is configured, it must be a dedicated
   absent or already-owned marker path, not a historical rollout receipt.
   Start reads this stable pin ahead of historical receipts and checks its
   HEAD and local origin/main on every invocation, including after reboot.
3. Synchronizes Desktop\\Worker using the same installer.
4. Registers a create-only, one-shot Task Scheduler action for the current
   interactive user, limited privilege and no stored password. The scheduled
   action is delayed 5 seconds and expires 25 seconds after scheduling.
   No breakaway flag, elevation or fallback process launcher is used.

The handoff receipt (lenovo-worker-handoff/1) binds marker, shortcut readback,
job ID, nonce and scheduled task. It is included in the original host result;
the collector verifies it against the authenticated request. Scheduled is
not proof that restart finished. Task Scheduler runs every action inside its
own scheduler Job Object, so the task instead proves it is outside a Job
Object owned by any configured worker or cleaner role: it opens the named
role jobs recorded in the configured state directories, requires both the
recorded role PID and its own process to be absent from every one of them,
and refuses restart-not-independent when a live role record cannot prove such
a named job or any membership readback is unavailable. Descendants of a job
member are themselves in that job, so this also covers the original worker's
process tree. Only then does it wait for the exact MAC-verified green result
AND its signed release before stopping anything, and rechecks the config and
revision. It uses
the noninteractive implementation behind Stop-Worker and Start-Worker, so
both configured queues are force-stopped and restarted by the existing
ownership checks. No extra confirmation or synthetic queue results.

Missing/failed/ambiguous evidence, expired window, changed revision/config,
or unavailable independent scheduler means no restart dispatch. The
one-shot ticket and local terminal restart-receipt.json live under
%LOCALAPPDATA%/task-runner/rollout-restarts/<nonce> outside the checkout
and queues. A replay cannot dispatch another restart. Read the terminal
receipt locally when available (restarted, late, refused or partial);
an absent receipt is unknown, not success. Do not repeat an uncertain
restart. The 25-second window is a dispatch and completion budget; if the
verified stop/start runs past it, report late, rather than aborting halfway
through an already started restart or claiming an on-time completion.
Existing worker ownership/SMB checks still apply.

No live Lenovo access is needed for review. Offline fixtures use disposable
local Git repositories, temporary Desktop paths and signed queues with
fixture-only keys. On Windows/Dell, also execute the native Shell Link COM
and one-shot Task Scheduler fixtures; the latter launches only a harmless
temporary action, never a production worker. The native Job Object evidence
must show both directions: a process inside the recorded worker job is
refused as restart-not-independent, and a real scheduled action that is
inside its own scheduler job is accepted and still completes after the
worker job is terminated. Test exact files via the affected selector and
record native timing/independence evidence; do not infer a native PASS from
POSIX tests or scheduling doubles.
