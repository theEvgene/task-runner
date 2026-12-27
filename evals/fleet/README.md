# Fleet replay with Codex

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
