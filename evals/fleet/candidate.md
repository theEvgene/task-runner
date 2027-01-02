# Candidate replay bundles

`candidate.py` turns the output of `cluster.py` into editable, offline replay
bundles for the existing `argv` and `holdout` command suites. It never invokes
Codex or changes `archive/`, the fixtures or the saved reports.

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

`generate` requires a new output directory. `regrade` reads the editable
bundle files back from `BUNDLES_DIR` and checks them against the saved
`argv-before.json`, `argv-after.json`, `holdout-before.json` and
`holdout-after.json` reports. Use `--evidence-dir DIR` on either command to
supply a different directory containing those four files.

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

## Bundle layout

`BUNDLES_DIR/manifest.json` records the input clusters, their digest, generated
bundle paths, cases, evidence verdicts and skipped clusters. Each bundle
directory contains:

- `context/` - copied archived context files (`system.md`, `argv.md`,
  `AGENTS.md`, `skills/...`) from the `0f7298d4` arm. These files are editable
  and are never read back from the repository archive.
- `provenance.json` - cluster identity, fixture provenance and both
  `ec16e68b`/`0f7298d4` archived context hashes.
- `cases.json` - editable request rows (`key`, `suite`, `id`, source, request).
- `expected.json` - expected argv array per case key.
- `tools.json` - simulated tool replies per case key (`help` is the observable
  "No help output available." reply).
- `evidence.json` - the initial regrade result written by `generate`.

Edit any of those files and run `regrade` again. The regrade report includes a
content digest of the edited bundle, and grading uses the edited request,
context and expected files. The `prompt(bundle, key)` helper reproduces the
offline subject prompt without exposing `expected.json`.

## Evidence verdict

For every case, `regrade` rebuilds Codex-style events from the saved answers and
exit code and calls the real grader (`replay.grade`, including its offline
`validate` check) rather than trusting saved status strings. A case is
`confirmed` only when the before run regrades to `wrong`, the after run regrades
to `pass`, and the before run exhibits the kind's specific flag defect:

- `jira-compact`: `--compact` is unexpected or a required flag is missing.
- `lan-timeout`: `--timeout-seconds`/`--artifact` is unexpected or
  `--timeout`/`--return-file` is missing.

The after answer must remove those defects while still passing. A missing row,
unknown status, incomplete/error status, nonzero exit, malformed answer or
status mismatch is `unconfirmed`; a wrong answer without the specific flag
defect is also `unconfirmed`. A bundle is confirmed only when all its cases are
confirmed, and the overall report is confirmed only when all bundles are
confirmed.

## Checks

```powershell
python -m unittest discover -s evals/fleet
git diff --check
```
