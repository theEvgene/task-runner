# Test design

Write contract and behavior tests at the cheapest level that proves the behavior. A disposable fixture that fails on the broken contract and passes on the fixed one beats a broad integration run that cannot name its assertion.

There is no coverage-percentage target: an arbitrary number measures lines, not the contracts that break in production. Add a test when a contract is unproven or a regression escaped; do not add tests to move a percentage.

## Selection in this repo

Run only the checks that exist:

- `npx lint-staged` (staged-file formatting).
- `node scripts/check-file-tokens.mjs` (staged-file token guard).
- `node scripts/check-file-tokens.mjs --base <base-SHA> --head <head-SHA>` (final range contents before review).
- `python -m unittest discover -s tests/<area> -v` (Python fixtures per
  area: `dell_lan`, `t_gitlab`, `release`, `runbook`, `lenovo_worker`,
  `lan_bridge`, and others under `tests/`; disposable local Git
  repositories, the real signed queue; no network, no live host).
- `node --test tests/fresh_base/` (Node fixtures for the base-only flow,
  same offline rules).
- `npm run test:affected` / `python scripts/affected_tests.py` (dependency-aware
  affected-test selector; walks static Python AST and JS/MJS import/path
  dependencies and defaults to `fast-unit` checks only).

Inspect the file-level plan with `--files <paths...> --dry-run --json`; execution
uses exactly its `test_files`, without expanding an empty or deleted selection
to the surrounding suite. A selected file that disappears requires a new plan.
Git range mode requires both `--base` and `--head`; NUL-delimited Git output
preserves Unicode names and both source and destination of renames.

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
