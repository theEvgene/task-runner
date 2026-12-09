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
Choose a new run directory outside all checkouts for each attempt. Name every
browser required by the selected config. Optional `cache` is an absolute
owner-approved installed browser cache; otherwise use the original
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

Read runDir/receipt.json and its logPath. A running receipt is not a result;
only a terminal passed/failed receipt with a child exit code and accessible
log proves completion. not-started is a refusal, not a failed test run;
unknown or absent receipts require operator inspection, not a success claim.
The actual child exit is preserved, and counts are null unless a valid JSON
report was produced. Revision drift invalidates a pass. A timeout terminates
only the owned test child; it is not evidence that all descendants stopped.
Use a different directory for another explicitly authorized run.

Offline pass/fail recipe (no GitLab):
`python -m unittest discover -s tests/readiness -p test_selected_playwright.py -v`.
The fixture uses real Node child processes and fake installed browser packages,
checks exit 0 and 7, missing CLI/browser, stale revision, incompatible packages
and the Windows port-guard response. To verify the existing route and real
Windows host, run the readiness suite and repeat the descriptor on an authorized
Dell worktree. A native guard refusal must never be overridden.
