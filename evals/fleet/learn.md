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

1. `python collect.py FILE...` emits a JSON array of fixed-shape sanitized
   failure events.
2. `python inner.py FILE...` must emit exactly a JSON array of those fixed-shape
   sanitized event records. Wrapper objects (`events`/`records`/`rows`) and
   events with private or extra fields are rejected; validated events are
   merged with `collect.py` events (exact duplicates removed).
3. `python cluster.py NEW_DIR/events.json` emits the cluster array. Kinds are
   restricted to the allowlist `jira-compact`, `lan-timeout`, `missing-command`
   and `generic`; priorities and exact cluster keys are validated.
4. `python candidate.py generate NEW_DIR/clusters.json --out NEW_DIR/bundles`
   creates editable replay bundles. The emitted manifest must be
   `fleet-replay-bundles/1` with exact keys, clusters and digest matching the
   pipeline input, exact skipped rows, and exact selected bundle entries.
   Every `sessions` value, including manifest `clusters` and `skipped` rows on
   stdout and disk and provenance `cluster`, must be a strict JSON integer
   `>= 1`; booleans and floats are rejected. `bundles/` on disk must match the
   emitted manifest and contain only the expected bundle directories and
   files: provenance, cases, expected, tools, context files, and evidence are
   schema-checked for exact keys, allowed cluster/kind values, canonical case
   coverage, and the recomputed bundle digest; symlinks, extras, and drift are
   rejected. In addition to those shape checks, every generated bundle field
   must exactly equal the trusted canonical bundle built from the pinned
   `argv.json`/`holdout.json` fixtures and archived context: provenance
   (cluster, fixture metadata/digests, archived versions and context hashes,
   and saved-evidence names), case metadata (`source` and `request`), expected
   commands (`expected.json`), tool replies (`tools.json`), and after-context
   content. Any mismatch is rejected even when all files, evidence, regrade,
   and the recomputed bundle digest agree. The separate editable candidate and
   sandbox workflow (`replay.py --init-sandbox`/`--sandbox`, and direct
   `candidate.py` use outside `learn.py`) remains unchanged and editable. Both
   `archived_context.files` and `archived_context.before_files`
   paths must be relative `/`-separated names with no drive prefixes,
   backslashes, anchors, empty components, or `.`/`..` components; validation
   applies the same safe path checks to both maps, walks bounded path
   components, and rejects invalid names before reading the context tree.
5. `python candidate.py regrade NEW_DIR/bundles` regrades the saved evidence.
   Its report must be `fleet-candidate-regrade/1` with exact keys: bundle
   results must cover exactly the selected bundles, match the on-disk bundle
   digests and evidence, cover canonical case keys, use allowlisted
   statuses/reasons/fields, include the exact unmapped-cluster issues (or none),
   and carry a verdict consistent with the bundle results and process exit.
   A bare verdict or any extra/private field is rejected. Every confirmed case
   must bind both `before` and `after` arm answers to the fixed canonical saved
   reports (`argv-before.json`, `argv-after.json`, `holdout-before.json`,
   `holdout-after.json`): each answer must be a non-empty command array of
   non-empty string tokens and exactly match the saved report answer and
   status. Null, private, invalid-shape, or non-canonical answers are rejected
   even when statuses, digests, evidence and regrade agree. Confirmed
   `unexpected_flags` and `missing_flags` are required and must exactly match
   trusted grading of the fixed canonical answer and expected fixture (before
   and after arms); unconfirmed arms, when diagnostics or an answer are present,
   must likewise match the trusted values. Synthetic private flags are rejected
   even when evidence and regrade agree.

Missing `collect.py`, `inner.py`, `cluster.py` or `candidate.py` is a missing
stage and exits `2` before `NEW_DIR` is created. Stage nonzero exits, malformed
JSON, invalid event/cluster shapes, missing or inconsistent generated
manifest/bundle files, invalid regrade reports, and an exit/verdict mismatch
all exit `2` with a fixed stage diagnostic. No traceback or stage
stderr/stdout is copied into diagnostics or artifacts.

## Artifacts and sanitization

`NEW_DIR` contains only sanitized pipeline artifacts:

- `collect.json` - validated canonical collect events.
- `inner.json` - validated canonical `inner.py` event array.
- `events.json` - de-duplicated merged events passed to clustering.
- `clusters.json` - validated allowlisted cluster array passed to candidate
  generation.
- `bundles/` - validated candidate manifest, provenance, cases, expected,
  tools, context files and evidence generated by `candidate.py`.
- `regrade.json` - canonical allowlisted regrade projection (only validated
  schema fields and nested case/arm fields are written).
- `report.json` - `fleet-learning-report/1` summary with verdict, stage status,
  relative artifact names and SHA-256 digests.

Input contents, stderr text, raw transcripts, credentials, private paths and
untrusted diagnostic strings are never written by the orchestrator. Stage
outputs containing extra or private fields fail closed instead of being
persisted. The top-level report contains only relative artifact names, counts,
statuses and digests. Raw answers from evidence or saved reports are never
copied into the orchestration summary (`report.json` or stdout). Sibling stages
are expected to emit sanitized JSON under their own contracts.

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
stage CLIs because they arrive separately. Tests include negative controls for
non-array/wrapped/private `inner.py` output, disallowed cluster kinds, bare or
extra-field manifest/regrade reports, input/disk manifest mismatches, missing
or extra bundle/case/context/evidence coverage, wrong digests, boolean/float
session counts in clusters, manifest stdout/disk and provenance, invalid
anchored/drive-relative context paths in both `files` and `before_files`
(even with recomputed digests), null/private/non-canonical confirmed answers
even when results agree, synthetic private or wrong valid flag diagnostics in
both before/after arms even when evidence and regrade agree, unconfirmed arm
answer/diagnostic binding, and private fields in nested results/arms.
`test_learn_strict.py` also builds bundles from the real `argv.json`/`holdout.json`
fixtures, archived context and fixed saved reports, confirming a full run and
asserting that raw answer tokens are absent from the orchestration summary.
It includes recomputed-digest tampering regressions for expected commands,
case metadata, provenance fixture digests, tool replies, and context content
(mirrored across evidence and regrade), rejecting every drift while the
positive real-fixture run and separate editable sandbox tests still pass.
Run:

```powershell
python -m unittest discover -s evals/fleet
git diff --check
```

For test-selection changes, run both mandatory isolated previews from the
repository root: a related production input alone (for example
`evals/fleet/learn.py`) must select `test_learn.py`, and an unrelated input
alone must not. Omit the test path from both previews.
