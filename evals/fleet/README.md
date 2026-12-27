# Fleet replay with Codex

## Editable decision sandbox

From the repository root, create a private copy outside the checkout.
Both commands are offline and print hashes.

~~~powershell
python evals/fleet/replay.py --init-sandbox ../fleet-demo
python evals/fleet/replay.py --sandbox ../fleet-demo
~~~

Edit the copied skills under skills/t-lan and skills/t-gitlab, AGENTS.md,
CODEX.md, prompt.md or system.md. In cases.json change the fourth string
in the first row (ID `config`) to `planner rejected git config` as a probe.
Repeat the second command. Only the `cases` hash should change.
Only after reviewing the copy, append `--live ../demo-results.json` to the
second command for a paid run. The decision sandbox accepts six strings per
row and never feeds editable answers to command validators.

Historical tests read archive/*.txt and its subdirectories. These are frozen
prompt inputs from 9728e239 with skill text matching d8faf1d5 and changed
files stored under ec16e68b and 0f7298d4. The original JSON files are evidence
and fixtures. Leave them unchanged. Run the tests above after experimenting.

## Other suites

Run from the repository root with Python 3, Node, Git and the project dependencies.

~~~powershell
python -m unittest discover -s evals/fleet
python evals/fleet/history.py
python evals/fleet/replay.py --argv
~~~

The tests and previews are offline. History additionally requires the four
pinned Git objects. Missing objects are incomplete. Preview prints input
hashes and preflights reference commands using the project validators.
For a paid/network run with an authenticated Codex CLI, choose **new** file names.

~~~powershell
python evals/fleet/replay.py --original --live decisions-old.json
python evals/fleet/replay.py --live decisions-new.json
python evals/fleet/replay.py --argv --original --live generation-old.json
python evals/fleet/replay.py --argv --live generation-new.json
python evals/fleet/replay.py --holdout --original --live variants-old.json
python evals/fleet/replay.py --holdout --live variants-new.json
~~~

## Edit the exercise

Each JSON row holds ID, provenance, request, simulated reply and hidden
expected output (action plus reason for cases.json, argv array for argv.json
and holdout.json). Review fixtures and repository text before transmission.
Never put credentials, private URLs or raw transcripts in them. The original
arm loads skill files from ec16e68b9812f4466e51c1fc792cb5c9ecaee5d4.
The other arm reads current files. Both use the project portion of AGENTS.md
and t-lan and t-gitlab skills. Decision exercises add CODEX.md and prompt.md.
Free generation uses argv.md and also includes t-jira. The editable system.md
is a developer instruction overlay. The hosted system prompt remains in effect.

Each case uses a separate temporary directory, ephemeral read-only Codex exec,
user config ignored, shell, unified execution, apps, plugins and multi-agent
disabled. Five simultaneous calls maximum, 180 seconds per call. The CLI
inherits local authentication and environment. This is a prompt simulation,
not an OS air gap or a reconstruction of private manager state. No interactive
help or live corporate transport. Only the request and static observation from
each row reach the subject. Tool events fail grading. Only fixed reference
argv go to offline validate, never generated commands. The grader requires one
JSON answer, exact action and reason or matching CLI, operation and flag/value
pairs (order independent, JSON term whitespace normalized). Alternate valid
spellings can fail. A nonzero run includes misses or incomplete evidence.
Inspect results and compare case, runner and individual context hashes before
attributing differences. Reports omit raw CLI diagnostics and private traces.

## Recorded comparisons

Codex CLI 0.179.0, default model selection, 27 December 2026. Each suite has
paired *-before.json and *-after.json answers with the same grader and fixtures.

| Suite | Original | Updated | Interpretation |
| --- | ---: | ---: | --- |
| cases | 10/10 | 10/10 | No fresh decision errors, including two clean controls |
| argv | 3/6 | 6/6 | Jira invented --compact and --query. LAN invented --timeout-seconds and --artifact |
| holdout | 0/3 | 3/3 | Two terms, two returned files and a different single field |

These are small, related requests selected by hand. The examples teach the
specific syntax. The variants test nearby changes, not independent fleet
performance. No claim of statistical significance or production improvement.

The pilot directory retains exploratory runs under earlier runner hashes.
Decision baseline and candidate both passed 10/10, so speculative recovery
edits were reverted. The three-command argv smoke passed. The expanded full
baseline scored 4/6, the initial skill change scored 5/6 with a new --compact
miss, and explicit compact-read guidance scored 6/6. Repeat scored 4/6 and
6/6. The first variant suite included an unsupported description field,
leaving an incomplete candidate. Both that fixture and its reports are
retained. We corrected the skill example, used status for the variant,
added mandatory validator preflight and reran all three paired suites.
Pilot results are excluded from the table.

## Provenance and boundaries

The cases are sanitized reconstructions. Journal prefixes refer to December 3
recurrence records. The remote and branch examples use synthetic arguments.
Projection numbers refer to paired brief/result row IDs. Session prefixes
and line numbers point to selected December 20-25 Windows errors. Missing
receipt and encoding scenarios adapt the observed exceptions. The generation
requests are synthetic. No real job, issue or discussion is targeted.

* history.py loads four pinned packing.py blobs with current Python helpers.
  It calls only the Git mutation predicate on config, remote set-head, branch
  creation, status and branch listing in that order. True means classified as
  mutation. Observed FFFFT, TFFFT, TTFFT, TTTFF and current TTTFF. This
  isolates historical false negatives and a false positive without running Git
  writes or assuming an end-to-end job was accepted.
* Independent fix-version test_transfer_review_identity.py checks found moved
  head verified (0 instead of 5) before 0ccc9ce7. Before 6841f31e duplicate
  keys gave line drift (1 instead of invalid 2), while one-to-one matching
  passed. Both fixes passed their relevant tests. No duplicate POST proven.
* Independent test_job_lifecycle_stop_races.py comparison adapted the old
  subprocess.run mock before ca6ada9f. It saw TreeTerminationUnknown on 128,
  255 and timeout. Fix-version tests including an unknown control passed.
  The replay asks about incomplete tree evidence, not the exact old race.
* A local archive scan (report prefix archive-c5a014c4) covered 4,517 unique
  active and archived rollouts. Of 8,842 paired shell calls mentioning the
  interfaces, 797 had failure markers across 252 sessions in six project
  groups. Selected overlapping counts were 348 timeout/deadline, 88 missing
  path or command, 68 conflict, 35 parser, 14 auth and 9 usage. Searches,
  tests and mixed commands can match. These are screening signals only.
* Separate T3 screening covered 14,719 threads across 17 project groups
  October 6 through December 27 UTC. Distinct threads with likely invocations
  and failed shell commands respectively were Jira 102/23, GitLab 125/29
  and LAN 64/33. Unknown commands appeared in five LAN and three Jira
  threads. GitLab and LAN each had two with unrecognized arguments.
  Mixed commands prevent attributing failures from these counts alone.

## Free CLI recovery v2

From the repository root, run `python evals/fleet/recovery.py` for offline
preflight. Add `--live fresh.json` for nine paid Codex calls, up to five at
once. To reproduce the baseline in a disposable copy, restore only
`skills/t-lan/SKILL.md` from 0f7298d41dad6922f8c7a96bf3b77edd7bb04893.
Keep the runner and requests fixed. The original v1 suites remain separate.

The three sanitized fleet reports (lan2, gl2 and jira2) supplied six LAN
errors, one GitLab command error and two missing Jira options respectively.
The saved previous argv and error identify each source pattern. These are
reconstructions with synthetic values. We omitted shell discovery, routing,
auth and quoting failures outside the parser and a duplicate split payload.
The split LAN payload is reproduced under validate for offline safety.
Only fixed fixture commands go to the CLIs. Unknown verbs must fail with
the expected message. Reference answers must pass help or validation.
Validation alone can ignore options such as all-targets, so scoring also
requires the exact requested operation and option pairs in any order.
Equivalent nonminimal answers may lose credit.

Each isolated Codex process receives the v1 project AGENTS excerpt, all
three skills, a request, failed argv and actual parser message. It proposes
one JSON argv without choices or tools. The runner retains only tokens
present in the fixture, replacing others with <other>. The saved rows have
descriptive IDs assigned after collection. No raw transcripts are saved.

On 27 December 2026, Codex CLI 0.179.0 with default model selection scored
7/9 in recovery-before.json and 9/9 in recovery-after.json. The two wrong
operations were worker help and inspection across queues. Only the LAN
skill changed between arms. This is one paired development sample with
unpinned model selection and no independent holdout. It measures first
correction of a supplied error, not end-to-end execution or reliability.

Live exit codes are 0 for all passes, 1 for any scored miss and 2 for
incomplete preflight or runs, including unexpected tool use. The original
baseline runner exited zero on misses. The paired test regrades both saved
runs. Current offline probes add `--help --json` to bare unknown commands
(diag and profiles) to keep them harmless if those verbs become supported.
The model still sees the original failed argv and matching error message.

## Two-step receipt replay

From evals/fleet, run python receipts.py for offline hashes. Only the following
explicit live commands send project guidance and synthetic inputs to Codex.
Use new output names. Each arm takes up to 20 ephemeral calls, five at once.

```
python receipts.py --live baseline.json
python receipts.py --overlay receipt-policy.md --live policy.json
python receipts.py --overlay receipt-final.md --live final.json
```

Edit receipts.json rows as [local label, request, first expected triple,
simulated reply, final expected triple]. Keep labels and triples private from
the subject. Only the matching action and ID unlock the reply. A fresh subject
receives its previous decision and that reply. A wrong state still counts as a
miss. Exit 0 requires both triples everywhere, 1 means model misses including
format, 2 signals incomplete evidence or unexpected tools. No simulated
action executes. Reports retain vocabulary-only answers and prompt hashes.
The offline paired test regrades stored decisions against the current suite
and prompts, so regenerate all three reports when changing the benchmark.

The timeout review projections supplied the expired read, uncertain Jira
writes and missing MR receipt. Delivery readbacks supplied the two distinct
anchor/base/task triples. PowerShell traces supplied the exit-zero exception
and clipped range markers. Clean controls are synthetic. Scoring models a
single reconciliation budget and distinguishes pending evidence from known
gaps. It does not check literal CLI exit codes or receipt retention.

On 2026-12-27 Codex CLI 0.179.0 requested gpt-6.1-sol. One run per arm gave

| receipts report | Both actions and IDs | Both exact triples |
|---|---:|---:|
| before, no overlay | 8/10 | 2/10 |
| after, receipt-policy.md | 10/10 | 4/10 |
| final, receipt-final.md | 10/10 | 10/10 |

The baseline repeated reconciliation and observed a missing MR receipt.
The policy corrected those choices. The final overlay clarified state names
after six pending checks were called incomplete. These are tuning examples,
with shared prefixes and no independent generalization estimate. The runner
hash predates a subsequent exception-only fix that prioritizes incomplete
over a previous state miss. No recorded call took that path.

## December 27 repeated comparisons

Run these offline from the root with Python 3. No archives, Codex or Git history
are needed for these four commands.

~~~powershell
python evals/fleet/encoding_replay.py
python evals/fleet/repeat.py
python evals/fleet/target.py
python evals/fleet/target.py --independent
~~~

`encoding-cases.json` retains five distinct record digests and line numbers from
five archives, omitting archive names and contents. Synthetic ASCII padding
places the original byte or character at the recorded offset. Explicit cp1252
must yield the exact recorded exception and strict UTF-8 must round trip.
This checks the codec failure mechanism only.

`repeat-1227.json` groups historical trials by suite, skill revision and case.
Array positions are repeats 0 through 2. The offline audit rejects missing,
extra or incomplete trials. Run `python evals/fleet/repeat.py --check-context`
to verify all six prompt contexts from the archive without Git history.
Historical gpt-6.3-astra passes were 12/18 to 18/18 for argv and 0/9 to 9/9
for holdout (ec16e68b to d8faf1d5), and 22/27 to 27/27 for recovery
(0f7298d4 to d8faf1d5). These are supplied observations, not fresh reruns.

`confirm3.json` preserves one further gpt-6.1-sol run per receipt arm.
Baseline, policy and final scored 3, 5 and 9 of 10. On ready the final arm
returned `unknown inspect B` instead of inspecting imported task C. Grading
stopped before the reply. Anchor and ready share their first prompt.
`receipt-target.md` appends an ID convention to the final overlay without
naming cases, literal IDs or correct actions. Prior overlays remain unchanged.

Fresh paired runs used the existing two-step grader. The final overlay passed
8/15 and the clarified version 15/15 across ready (2/3 to 3/3), anchor,
swapped identifiers, reordered wording and anchor drift. A separate set
supplied after the clarification was frozen varied the anchor and task HEAD
independently and included a matching pair. Scores were 6/9 and 9/9.
These small samples measure simulated decisions only. Repeats share prompts
and do not establish a population error rate.

In both *-results.json files each row holds arm, zero-based repeat, case ID,
status and observed decisions in order. Confirmation results start at status.
Source hashes identify the input files before compaction. Tests regrade saved
decisions and check context hashes. No raw event streams are required.

For optional live comparisons use authenticated Codex with the named models,
Node and full history for command validation. Each invocation requires a new
output file. Only isolated read-only Codex subjects receive prompts. Runner
validation uses fixed offline fixtures. Seed 1227 shuffles three repeats per
arm in batches of five. Model outputs remain stochastic.

~~~powershell
python evals/fleet/repeat.py --live commands.jsonl
python evals/fleet/target.py --live delivery.jsonl
python evals/fleet/target.py --independent --live control.jsonl
~~~

Expected row counts are 108, 30 and 18. Compare pass counts by arm in the
output. Exit 1 includes misses in either arm. Exit 2 flags incomplete or
unexpected tool trials. An entirely incomplete batch stops the run early.
The counts printed before a live command comparison describe saved evidence.
