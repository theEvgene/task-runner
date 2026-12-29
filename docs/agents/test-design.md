# Test design

Write contract and behavior tests at the cheapest level that proves the behavior. A disposable fixture that fails on the broken contract and passes on the fixed one beats a broad integration run that cannot name its assertion.

There is no coverage-percentage target: an arbitrary number measures lines, not the contracts that break in production. Add a test when a contract is unproven or a regression escaped; do not add tests to move a percentage.

## Selection in this repo

Run only the checks that exist:

- `npx lint-staged` (staged-file formatting).
- `node scripts/check-file-tokens.mjs` (staged-file token guard).
- `node scripts/check-file-tokens.mjs --base <base-SHA> --head <head-SHA>` (final range contents before review).
- `npm run test:affected` / `python scripts/affected_tests.py` (dependency-aware
  affected-test selector; walks static Python AST and JS/MJS import/path
  dependencies and defaults to `fast-unit` checks only).

### Routine verification

Run only affected tests through final checks. Run a full suite or collect
coverage only when the user explicitly requests that operation.

Pre-commit checks added, renamed and modified tests against the Git index
after formatting. It requires a real non-test file in that snapshot to select
each test through the affected graph. It never runs tests. Use `test_*.py`
or `*.test.mjs` under `tests/`, or `evals/fleet/test_*.py`. Stage helpers,
runtime files and explicit dynamic registrations together. Unstaged edits
cannot repair a missing edge. Run `python -I scripts/check_test_selection.py`
to repeat the check.

Both previews remain mandatory for each added, renamed or modified test.
Run two isolated previews with
`python scripts/affected_tests.py --dry-run --json --files <one-input>`.
Use a related production input alone for the positive preview and verify
that the test file appears in `selected_suites[].test_files`. Use an unrelated
input alone for the negative preview and verify that the file is absent.
Omit the test path and all other changes from both previews so direct
selection cannot mask a missing dependency. Investigate unexpected results.

For execution, run the selector once with all changed paths. For example, in PowerShell:

```powershell
python scripts/affected_tests.py --files tests/affected_tests/test_exact_selection.py --json > "$env:TEMP/affected-$PID.json"
$affectedExit = $LASTEXITCODE
```

Read the saved JSON and propagate the captured exit code to the caller. Execution
already returns the plan (`selected_suites` and their `test_files`) alongside
`results`. Outside the required previews, use `--dry-run --json` only
when you need to inspect scope before execution.
For a Git range replace `--files ...` with both `--base` and `--head`.
NUL-delimited Git output preserves Unicode names and both sides of renames.

On failure, retain the command, revision and changed paths with the JSON outside
the checkout before another run overwrites it. Inspect each failed result's
`id`, `runner`, `test_files`, `exit_code` and `output_tail`. The tail covers
only the last 15 lines. If it omits the cause, capture full output from the
smallest failing file or case with its native runner, for example:

```powershell
python -m unittest discover -s tests/affected_tests -p test_exact_selection.py -v
```

Use that focused check while fixing the failure. For final checks,
select against the complete final diff. If selection fails or misses a known
consumer, run only the affected files or cases directly and report any
unresolved selection gap. An empty or
deleted selection runs no surrounding suite and proves no tests passed.
Recompute selection if a selected file disappears.

Literal help/hint/description/guide text and prose links are presentation, not
content dependencies. Tests that actually read a document still run for that
document. Exact paths, executable child-command literals, Python imports and
JS side-effect imports retain their dependencies. For runtime inputs that the
static graph cannot see (such as computed child programs), declare a narrow
`RUNTIME_INPUTS` entry with its consuming test and add a selection regression.
Do not exclude real consumers merely to reduce the selected count.

Command-guarded lazy CLI dispatch edges that the import graph cannot narrow are
listed in `GITLAB_COMMAND_DISPATCH` (`scripts/affected_tests_dispatch.py`) with the exact
command that reaches them. Reverse traversal keeps that command guard across the
edge and selects a test only when its source or tests-local helper actually uses
the command literal (not a docstring, comment or schema identifier). Direct
changes to a dispatcher, shared dependencies, unconditional imports and unlisted
dynamic dispatch keep the ordinary broad traversal.

### Check tiers and uncovered-risk justifications

The selector runs the affected unit suites. Use `--include-heavy` to list additional checks and their reasons. Run a listed command separately when the change carries that risk.

- `token-guard` (`node scripts/check-file-tokens.mjs`): catches files over the
  5,500-token pre-commit ceiling.
- `lint-staged` (`npx lint-staged`): enforces Prettier whitespace/formatting.
- `evals` (`python scripts/t-gitlab.py eval`): standalone multi-step agent
  CLI scenario regression check; never part of CI or default unit loops.
- `live-lenovo` (manager-owned live acceptance): verifies real corporate GitLab
  REST payloads and `dp glab` authentication over the signed Lenovo bridge.

`npm run typecheck` script entry is absent because there is no TypeScript
source to typecheck.
