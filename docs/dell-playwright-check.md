# Dell isolated Playwright selected check

Use the canonical selected-check entrypoint; no separate runner or package install.
Put the descriptor outside every checkout. Example (replace paths and the exact
40-hex revision with observed values):

~~~json
{
  "schema": "dell-playwright-check/1",
  "worktree": "D:/worktrees/task",
  "config": "D:/worktrees/task/playwright.config.ts",
  "filter": ["tests/ui.spec.ts"],
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "runDir": "D:/task-runner-runs/task-ui-01",
  "browsers": ["chromium"],
  "port": 8098,
  "timeoutSeconds": 600
}
~~~

Run `python scripts/readiness/selected.py --playwright <absolute-descriptor.json>`.
Choose a new run directory outside all checkouts for each attempt. The runner
claims it exclusively before launching anything.

A setup refusal - invalid descriptor or revision, a protected, existing or
inaccessible run directory, or failure creating the new log or isolated profile -
happens before any receipt is written. It prints a `not-started` receipt to
stdout with CLI exit 2, null logPath and receiptPath, and nothing is written; no
existing receipt is read, reused or overwritten. A partially prepared new
directory may remain for diagnosis; choose a fresh path for the next authorized
attempt.

A preflight refusal after setup, once the claimed run directory and its log
exist - missing config, Node, CLI or browser, a version mismatch, a stale
revision, or a blocked/unverified port guard - writes `state: not-started` with
its reason, non-null logPath and receiptPath inside the claimed run directory,
and exits 1. Exit 1 therefore does not distinguish a refusal from a failed test;
read `receipt.state` from the receipt printed by the current invocation.

Name every browser required by the selected config. Optional `cache` is an
absolute owner-approved installed browser cache; otherwise use the original
PLAYWRIGHT_BROWSERS_PATH or original LOCALAPPDATA/ms-playwright.
A relative cache (including Playwright's special "0") refuses.

The runner resolves Node in the original environment (including mise), reads
the worktree-local @playwright/test CLI and verifies installed package versions
and Node minimum engines. It checks the real local browser launch using the
installed cache, then invokes the local CLI with the exact config and filters.
The original absolute cache remains accessible inside a fresh LOCALAPPDATA.
The existing worktree/revision and port guards are checked before the probe
and immediately before the test child. Nothing installs browsers or kills
foreign listeners. Package engines outside the supported >=version form
refuse rather than assuming compatibility.

Read the receipt printed by this invocation and follow its non-null receiptPath
and logPath; never infer completion from an old file at runDir/receipt.json. A running receipt is not a result;
only a terminal passed/failed receipt with terminationConfirmed=true, a
child exit code and accessible log proves completion. not-started is a
refusal, not a failed test run. The actual child exit is preserved; revision
drift invalidates a pass.

On timeout or interrupted/failed wait, the runner requests termination of
only its owned child, then waits at most another 10 seconds. The receipt
records the original reason, childPid, terminationConfirmed, and the kill
and wait outcomes in stop (error types, not raw diagnostics). A confirmed
exit after timeout is failed even if its exit code is zero. When stopping
or waiting fails and the exit cannot be confirmed, the final receipt is
unknown (CLI exit 3), with terminationConfirmed=false and exitCode=null.
The runner retains the isolated profile and logs and does not report
partial counters or an unverified final revision. An unknown result requires
operator inspection before any retry; the PID is evidence, not authorization
to kill another process. A confirmed direct-child exit does not prove that
every descendant stopped. Use a different directory for another explicitly
authorized run only after reconciling the old one.

Offline pass/fail recipe (no GitLab):
`python -m unittest discover -s tests/readiness -p "test_selected_playwright*.py" -v`.
The fixture uses real Node child processes and fake installed browser packages,
checks exit 0 and 7, missing CLI/browser, stale revision, incompatible packages
and the Windows port-guard response. Child-process doubles also cover a
second wait timeout after kill, failed kill/wait, confirmed termination,
and interruption, including the final on-disk receipt and retained profile.
To verify the existing route and real Windows host, run the readiness suite
and repeat the descriptor on an authorized Dell worktree. A native guard
refusal must never be overridden.
