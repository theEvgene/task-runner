# Two-host rollout (issue #133)

One supported scenario updates Dell and Lenovo to one explicitly chosen
published revision of task-runner. For the dual-repo run (task-runner +
Personal Agent Toolkit under one verifiable launch, issue #162) use
`docs/two-host-dual-rollout.md` instead; the per-host rules below are
shared by both.

One supported scenario updates Dell and Lenovo to one explicitly chosen
published revision, installs the sole `t-jira` Jira skill on Lenovo (skipped on
Dell for `t-jira` revisions; legacy pre-`t-jira` revisions still validate legacy
skills), and verifies revision and installed files per machine. Reuses
`scripts/install-cli-jira-skills.mjs` and the signed LAN route
(`docs/lan-bridge.md`). No live run happens without separate authorization.

## Inputs (owner-provided, never invented)

- Published `targetSha` (full SHA) plus `isLatest` (`true` only when the
  target is the verified `origin/main` tip).
- Dell checkout path, Lenovo checkout path (username-free: `Documents`
  `repositories\task-runner` resolved on Lenovo), Lenovo Node path.
- Skills dirs on each host, queue dir + 32-byte key file, LAN share dir.

## Freshness (enforced in the executable path)

`isLatest true` still requires the caller to pass the verified
`origin/main` tip, but the executable never trusts that flag alone:
`apply-host.mjs` runs `git fetch -q origin` itself with the host git
credentials and then requires `target == origin/main` (fetched readback).
A stale local `origin/main` that happens to equal an old target therefore
refuses as `revision-mismatch` once the fetch moves the ref. A pinned older
revision always uses `isLatest false`: it skips the freshness fetch, checks
out detached `HEAD` at the target, leaves `main` untouched, and is never
declared current. Final verification on both hosts is branch `main` with
`HEAD == origin/main == target` for latest; `verify-readback.mjs` and
`lib.verifyLenovoPayload` enforce the same `originMain` binding.

## Steps

1. Verify the published target on Lenovo (`git ls-remote` there or a
   prior verified readback). Never guess it on Dell.
2. Build the Lenovo job (Dell, files only):
   `node scripts/two_host_rollout/request-rollout.mjs --node <abs> ...`.
   Submit through the signed client with the exact flags:

   ```text
   python scripts/lan_bridge/lan_bridge.py submit \
     --queue <queue-dir> --key-file <key-path> \
     [--key-format raw|base64] \
     --command-file <cmd-file> --cwd <lenovo-checkout> \
     --timeout <remote-seconds> --max-output <bytes> \
     --dialect powershell --expected-cwd <lenovo-checkout>
   ```

   `--cwd` is the worker's working directory; `--expected-cwd` carries the
   same absolute Lenovo checkout inside the MAC and the worker refuses
   (`target-cwd-mismatch`, sealed terminal error) before claiming or
   spawning anything when they differ. Omit `--expected-cwd` only when the
   target cannot be pinned: the job then stays `unverified-target`. Observe
   the SAME id every 30 s for 10 min (`docs/lan-bridge.md` observation
   rule: `fetch --timeout 600 --poll 30` or `get.py --window 60 --poll 30
--max-windows 10`). A short-timeout expiry is **unknown** with the
   same-id resume action: re-fetch the SAME id, never submit a new id while
   unknown. Report `no response` only after the full 600 s watch.

3. Run the Dell host step locally with the same target:
   `node scripts/two_host_rollout/apply-host.mjs --checkout <dell> ...`.
4. Collect the Lenovo receipt ONLY from the MAC-verified same-job fetch
   stdout (never hand-copy a receipt file) with the exact flags:
   `node scripts/two_host_rollout/collect-lenovo-result.mjs --queue
<queue> --key-file <key> [--key-format raw|base64] --job-id <JOBID>
--target-sha <sha> --is-latest true|false --out <lenovo.receipt.json>
--bridge scripts/lan_bridge/lan_bridge.py --python <python>
--fetch-timeout 600 --poll 30`.
   The fetch inside is the signed `lan_bridge.py fetch --queue <queue-dir>
--key-file <key-path> [--key-format raw|base64] --id <same-job-id>
--timeout 600 --poll 30`. The script binds the sealed job command to
   this rollout, checks transport (`timed_out`, `output_truncated`,
   status) then the stdout receipt (schema, target, flag, per-host rules
   including `branch/main` and `originMain` for latest), and writes
   `--out`. Exit `0` collected (a refused host verdict is still saved and
   combines to `partial`); exit `1` terminal mismatch/failure (NEW id only
   after a fix, never automatic); exit `3` unknown (slot stays occupied,
   re-fetch the SAME id with the same `fetch --timeout/--poll`).
5. Combine both receipts:
   `node scripts/two_host_rollout/verify-readback.mjs --dell-receipt
<dell.receipt.json> --lenovo-receipt <lenovo.receipt.json
(collect --out)> --target-sha <sha> --is-latest true|false`.
   Report `updated` only when both receipts verify against the same
   target.

## Per-host rules (enforced by apply-host)

- Latest (`--is-latest true`): `git fetch -q origin` first, then clean
  checkout, `target == origin/main` (fetched), local `main` ancestry
  required; finish on branch `main` with `HEAD == origin/main == target`,
  no detached HEAD, no force over divergent commits.
- Pinned older (`--is-latest false`): clean checkout, detached `HEAD` at
  target, `main` ref untouched, never declared current.
- Ownership is preflighted against the working tree before any checkout
  mutation (same bytes the installer hashes) with the target blobs proven
  present first, and revalidated immediately after mutation.
  Two managed models are recognized with the same basis before any
  change (`scripts/two_host_rollout/skills-assess.mjs`): proven
  junctions into the rollout checkout (release-installer model; they
  follow the checkout across revisions, no reinstall) and managed
  copies with a current `runtime-manifest.json` whose every listed
  payload file hashes to its entry. Proven stale copies are removed
  and reinstalled through the existing copy installer after ownership
  `ownership-conflict` (foreign link, missing manifest, changed copy, mixed
  junction+copy models, unproven stale install) refuses with the checkout
  untouched when detected pre-mutation, and with the new `HEAD` readback
  and the skills dir untouched when detected post-mutation. When upgrading
  to a `t-jira` revision, preflight validates `t-jira` (Lenovo/unknown;
  skipped on Dell) and post-mutation retires proven owned `cli-*`
  junctions/copies reversibly outside `skillsDir` via
  `scripts/legacy-cli-jira-migration.mjs` (rechecked at mutation point,
  rolled back if `t-jira` install fails), while preserving and reporting
  unproven, foreign, or user-modified `cli-*` entries (`receipt.legacyMigration`).
  `diagnose-checkouts.mjs` reports the same `legacyMigration` plan
  read-only. No destructive `git reset --hard` rollback is attempted;
  post-update `install-failed` reports the moved `HEAD` instead of hiding it.
- Refusals name the cause and actual state: `dirty-checkout`,
  `diverged`, `wrong-branch`, `revision-mismatch`,
  `ownership-conflict` (foreign link, missing manifest, changed copy,
  mixed models, or unproven stale install â€” never overwritten),
  `partial-install`, `install-failed`, `git-failed`. Partial success is
  `partial`, never `updated`. Rerun with the same revision is safe;
  success leaves no `*.install-*` or `*.bak` backups and no secrets in
  argv or receipts.

## Diagnose (read-only, issue #161)

```text
node scripts/two_host_rollout/diagnose-checkouts.mjs --checkout <dir> [--checkout <dir> ...] --target-sha <sha> --is-latest true|false --skills-dir <dir> [--skills-dir <dir> ...] [--origin-ref refs/remotes/origin/main] [--out <file>]
```

One `--skills-dir` is shared by every candidate; one per `--checkout` in
the same order selects distinct skill dirs. The report shows per checkout:
repository path, branch, `HEAD`, target remote ref plus reachability
(a time-bounded `ls-remote --heads` probe, never `fetch`: a hung network
reads as unreachable, never hangs the diagnosis), `HEAD`-to-target
ancestry (`merge-base --is-ancestor`), dirty/detached flags, and the full
per-skill link list (`dir`/`file`/`symlink`/`junction`/`missing` with its
basis for every skill, even when one of them is an ownership-conflict:
`current` for a managed junction into the checkout or a copy with a
current manifest and matching payload, `stale` for a managed copy made
for another revision, `ownership-conflict` for a foreign link, a missing
manifest, or a changed copy). Unknown facts (`head`, cleanliness, remote
ref) are reported as `unknown`, never as clean or current.

Pinned mode (`--is-latest false`) deliberately does not gate on the remote
or on ancestry: `apply-host` pinned performs `checkout --detach <target>`
without any fetch and leaves branch refs untouched, so a clean detached
checkout away from the target is a `ready-pinned-move`, and remote/ancestry
stay visible in the entry fields without blocking. Latest mode still
requires a reachable remote, `target == origin/main`, branch `main`, and
ancestry (else `diverged`).

With several candidates the report carries a deterministic selection
(sorted by checkout path): one ready copy is a `justified-choice`, more
than one ready copy is `ambiguous` (rerun with a single `--checkout`),
and no ready copy reports the top blocker (`no-ready-candidate`).
Dirty, diverged, detached, wrong branch, revision mismatch and
unreachable remote are explicit; no branch or user data changes.
`reset`, `force`, `fetch`, `checkout` and deletion never run here:
facts are point-in-time and `apply-host` reverifies via its
authenticated fetch immediately before any authorized rollout.

## Verification (local only)

For guide-only edits, stage the changed guides and run the staged file
guard once with `node scripts/check-file-tokens.mjs`. Check the Desktop
Worker link in both guides with one command.

```text
python tests/lenovo_worker/test_worker_desktop_entry.py EntryTests.test_three_shortcuts_and_canonical_route
```

For runtime changes, select each affected case by exact name and file.
For example, to check partial success reporting, run

```text
node --test --test-name-pattern="^partial success is never reported as full$" tests/two_host_rollout/rollout-lib.test.mjs
```

Confirm the named case ran and passed. Include affected cases from
`tests/two_host_rollout/` for host updates (`apply-host.test.mjs`),
skill ownership (`apply-host-skills.test.mjs`), receipt collection
(`collect-result.test.mjs`), diagnosis (`diagnose-checkouts.test.mjs`)
or integration (`rollout-scenario.test.mjs`).

## Latest Lenovo worker handoff (#222)

The latest signed request carries a unique restart nonce. After verified
checkout and skills readback, Lenovo pins the revision, synchronizes
Desktop\\Worker and schedules the independent one-shot restart. The signed
result and release gate actual Stop/Start. Follow [Desktop Worker and
restart evidence](lenovo-worker-desktop.md), including the first-deployment
compatibility step, 25-second budget and separate restart receipt.
