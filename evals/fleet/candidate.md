# Candidate replay bundles

`candidate.py` turns the output of `cluster.py` into editable, offline replay
bundles for the existing `argv` and `holdout` command suites. Bundles can be
inspected or changed for offline experiments, but `regrade` only confirms an
exact reconstruction of the canonical archived bundle. It never invokes Codex
or changes `archive/`, the fixtures or the saved reports.

## CLI

From the repository root:

```powershell
python evals/fleet/candidate.py generate CLUSTERS.json --out BUNDLES_DIR
python evals/fleet/candidate.py regrade BUNDLES_DIR
```

`CLUSTERS.json` is the JSON array emitted by `cluster.py`; `-` reads the same
array from stdin. Each object must contain exactly `kind` (non-empty string),
`sessions` (positive integer) and `priority` (`observe`, `candidate`, `required`
or `urgent`). Duplicate kinds and duplicate JSON keys are rejected before any
output is created.

`generate` requires a new output directory. `regrade` reads the manifest and
bundle files back from `BUNDLES_DIR` and checks them against the saved
`argv-before.json`, `argv-after.json`, `holdout-before.json` and
`holdout-after.json` reports. It reconstructs the canonical fixture cases,
expected argv, simulated tools, provenance and archived context locally from
the pinned `argv.json`/`holdout.json` fixtures and the archived
`ec16e68b`/`0f7298d4` context, and requires exact input equality. Use
`--evidence-dir DIR` on either command to supply a different directory
containing those four reports.

Exit codes are `0` for generated bundles or a fully `confirmed` regrade, `1`
when regrade returns `unconfirmed`, and `2` for invalid input, an existing
output path or missing/invalid evidence files. Diagnostics never include a
traceback.

## Mapping and skipped clusters

Priority `observe` clusters are skipped. Supported kinds map to existing
archived fixtures as follows; other kinds are skipped with reason
`unmapped-kind` and listed in `manifest.json`:

| Cluster kind   | Suite and case IDs            |
| -------------- | ----------------------------- |
| `jira-compact` | `argv/fields`, `holdout/read` |
| `lan-timeout`  | `argv/file`, `holdout/files`  |

A cluster with any priority other than `observe` that is not one of the mapped
kinds keeps the overall regrade verdict `unconfirmed`, even when all mapped
bundles are individually confirmed.

## Bundle layout

`BUNDLES_DIR/manifest.json` records the input clusters, their digest, generated
bundle paths, complete case keys, evidence verdicts and skipped clusters.
`regrade` requires the manifest's schema, cluster list and digest, skipped
rows, bundle key/path entries and complete case keys to stay consistent with
one another. Each bundle directory contains:

- `context/` - copied archived context files (`system.md`, `argv.md`,
  `AGENTS.md`, `skills/...`) from the `0f7298d4` arm.
- `provenance.json` - cluster identity, fixture provenance and both
  `ec16e68b`/`0f7298d4` archived context hashes.
- `cases.json` - request rows (`key`, `suite`, `id`, source, request) for the
  complete mapped case set of the bundle kind.
- `expected.json` - expected argv array per case key.
- `tools.json` - simulated tool replies per case key (`help` is the observable
  "No help output available." reply).
- `evidence.json` - the initial regrade result written by `generate`.

The editable files can be changed for local experiments, and the regrade
report still includes a content digest of the edited bundle. However, any
drift in context, cases, expected argv, simulated tools, provenance or the
cluster makes regrade `unconfirmed` before grading starts. Context and
provenance comparisons are order-sensitive: context keys, provenance entries
and `archived_context.files`/`before_files` must stay in canonical archived
order (for example `system.md`, `argv.md`, `AGENTS.md`, `skills/t-lan`,
`skills/t-gitlab`, `skills/t-jira`), and reordered context is rejected even
when the sorted-key bundle digest is unchanged. Only the immutable canonical
fixture rows and archived contexts are used as grader references; edited
expected argv never reaches the validator subprocess. The `prompt(bundle, key)`
helper reproduces the offline subject prompt in canonical context order without
exposing `expected.json`.

## Evidence verdict

Before grading, `regrade` requires every saved report's `cases` digest to
match the pinned suite fixture and its ordered `context` hashes to match the
corresponding archived context (`ec16e68b` before, `0f7298d4` after). A
mismatched hash, content or key order makes every affected case `unconfirmed`
without calling the grader.

For every mapped case, `regrade` rebuilds Codex-style events from the saved
answers and exit code and calls the real grader (`replay.grade`, including its
offline `validate` check) against the immutable canonical expected argv rather
than trusting saved status strings. A case is `confirmed` only when the before
run regrades to `wrong`, the after run regrades to `pass`, and the before run
exhibits the kind's actual specific flag defect with the correct command:

- `jira-compact`: the before answer has the same program/operation as the
  canonical command and actually contains unexpected `--compact` in an option
  position.
- `lan-timeout`: the before answer has the same program/operation as the
  canonical command and actually contains unexpected `--timeout-seconds` in an
  option position.

Options occupy positions 2, 4, 6, ... after the program and operation, and the
following positions are their values. A token such as `--compact` or
`--timeout-seconds` inside a value slot (for example
`t-jira read-fields --issue --compact --fields summary,status`) is a value, not
an option, so it does not count as the specific defect. Missing unrelated flags
alone, a different command, or `--artifact` without `--timeout-seconds` is not
a specific defect. The after answer must remove the defect while still
passing. A missing row, unknown status, incomplete/error
status, nonzero exit, malformed answer or status mismatch is `unconfirmed`; a
wrong answer without the specific flag defect is also `unconfirmed`. A bundle
is confirmed only when all its cases are confirmed, and the overall report is
confirmed only when all bundles are confirmed, no manifest inconsistency is
present, and no unmapped non-observe cluster exists.

## Checks

```powershell
python -m unittest discover -s evals/fleet
git diff --check
```
