# Fleet learning orchestrator

`learn.py` is the offline entry point that runs the complete fleet learning
pipeline into a new local directory. It invokes only sibling Python CLIs with
their fixed contracts; it never invokes Codex, a shell, corporate transport, or
the network.

## CLI

From the repository root:

```powershell
python evals/fleet/learn.py FILE... --out NEW_DIR
```

`FILE...` are JSONL or JSON session inputs. `NEW_DIR` must not exist and is
created only after all four sibling stage scripts are present. Stdin input
(`-`) is rejected because two stages consume the same inputs.

## Stages

Stages run in this fixed order, and the first failure stops the pipeline:

1. `python collect.py FILE...` emits fixed-shape sanitized failure events.
2. `python inner.py FILE...` emits sanitized JSON. A JSON array of valid event
   records, or an `events`/`records`/`rows` container holding one, is validated
   and merged with `collect.py` events (exact duplicates removed). Other valid
   sanitized JSON is retained in `inner.json` without merging.
3. `python cluster.py NEW_DIR/events.json` emits the cluster array.
4. `python candidate.py generate NEW_DIR/clusters.json --out NEW_DIR/bundles`
   creates editable replay bundles.
5. `python candidate.py regrade NEW_DIR/bundles` regrades the saved evidence.

Missing `collect.py`, `inner.py`, `cluster.py` or `candidate.py` is a missing
stage and exits `2` before `NEW_DIR` is created. Stage nonzero exits, malformed
JSON, invalid event/cluster shapes, missing generated `bundles/manifest.json`,
and an exit/verdict mismatch all exit `2` with a fixed stage diagnostic. No
traceback or stage stderr/stdout is copied into diagnostics or artifacts.

## Artifacts and sanitization

`NEW_DIR` contains only sanitized pipeline artifacts:

- `collect.json` - validated collect events.
- `inner.json` - canonical parsed output from `inner.py`.
- `events.json` - de-duplicated merged events passed to clustering.
- `clusters.json` - validated cluster array passed to candidate generation.
- `bundles/` - candidate manifest, provenance, cases, context and evidence.
- `regrade.json` - canonical candidate regrade report.
- `report.json` - `fleet-learning-report/1` summary with verdict, stage status,
  relative artifact names and SHA-256 digests.

Input contents, stderr text, raw transcripts, credentials, private paths and
untrusted diagnostic strings are never written by the orchestrator. The
top-level report contains only relative artifact names, counts, statuses and
digests. Sibling stages are expected to emit sanitized JSON under their own
contracts.

## Exit codes and unconfirmed evidence

- `0` - every stage completed and candidate regrade verdict is `confirmed`.
- `1` - every stage completed but candidate regrade verdict is `unconfirmed`;
  `report.json` and `regrade.json` are written with `verdict: unconfirmed`.
- `2` - invalid input, existing output path, missing stage/script, failed stage,
  invalid shape, missing candidate output, or inconsistent regrade exit/verdict.

`1` is a completed offline run with unconfirmed evidence, not a missing stage or
infrastructure failure. Only `0` is confirmed learning evidence.

## Closeout

After the command finishes, read `report.json` and follow its verdict:

- On `0`, verify the report digest entries and retain `NEW_DIR` as the
  confirmed local receipt.
- On `1`, inspect `regrade.json` and the bundle `evidence.json` files. Edit
  bundle files and rerun `python evals/fleet/candidate.py regrade
  NEW_DIR/bundles`, or rerun `learn.py` with a different new `--out`; do not
  present an unconfirmed run as confirmed or overwrite `NEW_DIR`.
- On `2`, treat any partial `NEW_DIR` as incomplete and not acceptable evidence.
  Fix the named missing stage or input and rerun with a fresh `--out`.

Closeout performs no live calls, publication, upload, or automatic deletion.
Keep artifacts local and private; remove temporary runs only after review and
evidence capture.

## Tests

All tests are offline; `test_learn.py` mocks sibling `inner.py`/`candidate.py`
stage CLIs because they arrive separately. Run:

```powershell
python -m unittest discover -s evals/fleet
git diff --check
```

For test-selection changes, run both mandatory isolated previews from the
repository root: a related production input alone (for example
`evals/fleet/learn.py`) must select `test_learn.py`, and an unrelated input
alone must not. Omit the test path from both previews.
