import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const applyHost = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "apply-host.mjs"
);
const verifyReadback = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "verify-readback.mjs"
);

const RUNTIME_FILES = [
  "scripts/jira-protocol.mjs",
  "scripts/jira_protocol/protocol.mjs",
  "scripts/jira_protocol/operations.mjs",
  "scripts/jira_protocol/operations-shared.mjs",
  "scripts/jira_protocol/operations-transition.mjs",
  "scripts/jira_protocol/operations-assign.mjs",
  "scripts/jira_protocol/operations-epic.mjs",
  "scripts/jira_protocol/operations-subtask.mjs",
  "scripts/jira_protocol/operations-flag.mjs",
  "scripts/jira_protocol/route.mjs",
  "scripts/jira_protocol/batch.mjs",
  "scripts/jira_protocol/batch-parse.mjs",
  "scripts/jira_protocol/batch-journal.mjs",
  "scripts/jira_protocol/batch-plan.mjs",
  "scripts/jira_protocol/batch-execute.mjs",
  "scripts/jira_protocol/handoff.mjs",
  "scripts/jira_protocol/extract.mjs",
  "scripts/jira_protocol/siblings.mjs",
  "scripts/jira_protocol/read-fields.mjs",
  "scripts/jira_protocol/html-form.mjs",
  "docs/jira-protocol.md",
  "docs/jira-protocol-subtasks.md",
  "docs/jira-protocol-batch.md",
  "docs/jira-protocol-handoff.md",
  "docs/jira-protocol-read-fields.md",
];
const T_JIRA_FILES = [
  ...RUNTIME_FILES,
  "skills/t-jira/SKILL.md",
  "skills/t-jira/scripts/resolve.ps1",
  "scripts/t-jira.mjs",
  "scripts/t-jira-store.mjs",
  "scripts/t-jira-chunks.mjs",
];

function git(args, cwd) {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

function commitAs(repo, message) {
  git(
    [
      "-c",
      "user.name=t",
      "-c",
      "user.email=t@t",
      "commit",
      "-q",
      "-m",
      message,
    ],
    repo
  );
}

function runApply(args) {
  try {
    const out = execFileSync("node", [applyHost, ...args], {
      encoding: "utf8",
    });
    return { code: 0, json: JSON.parse(out) };
  } catch (error) {
    const text = `${error.stdout ?? ""}`;
    const line = text.trim().split("\n").pop() ?? "";
    return { code: error.status ?? 1, json: JSON.parse(line), raw: text };
  }
}

// One bare origin plus one clone holding the committed runtime. Extra
// commits model behind/diverged/dirty states. Fast local git only.
function makeCheckoutFrom(files) {
  const root = mkdtempSync(join(tmpdir(), "two-host-"));
  const remote = join(root, "origin.git");
  git(["init", "--bare", "--initial-branch=main", "-q", remote], root);
  const work = join(root, "work");
  git(["clone", "-q", remote, work], root);
  git(["checkout", "-q", "-b", "main"], work);
  for (const relative of files) {
    const src = join(repoRoot, relative);
    const dst = join(work, relative);
    mkdirSync(dirname(dst), { recursive: true });
    if (relative === "scripts/jira-protocol.mjs")
      writeFileSync(dst, "// Historical runtime payload fixture\n");
    else cpSync(src, dst);
  }
  git(["add", "-A"], work);
  commitAs(work, "runtime");
  git(["push", "-q", "origin", "main"], work);
  return { root, remote, work };
}

function makeCheckout() {
  return makeCheckoutFrom(T_JIRA_FILES);
}

function makeLegacyCheckout() {
  return makeCheckoutFrom(RUNTIME_FILES);
}

test("behind main fast-forwards and verifies branch, SHA, cleanliness", () => {
  const { work } = makeCheckout();
  writeFileSync(join(work, "v2.txt"), "v2\n");
  git(["add", "-A"], work);
  commitAs(work, "v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "dell.json");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(r.code, 0);
  assert.equal(r.json.verdict, "updated");
  assert.equal(git(["symbolic-ref", "--short", "HEAD"], work), "main");
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    target.toLowerCase()
  );
  assert.equal(git(["status", "--porcelain"], work), "");
  assert.equal(r.json.clean, true);
  assert.ok(existsSync(join(skills, "t-jira", "runtime-manifest.json")));
  assert.deepEqual(r.json.skills.files, ["t-jira"]);
  assert.equal(
    JSON.parse(readFileSync(receipt, "utf8")).head.toLowerCase(),
    target.toLowerCase()
  );
});

test("clean detached HEAD on target ends on main without detached HEAD", () => {
  const { work } = makeCheckout();
  const target = git(["rev-parse", "HEAD"], work);
  git(["checkout", "-q", "--detach", target], work);
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "host.json");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(r.code, 0);
  assert.equal(git(["symbolic-ref", "--short", "HEAD"], work), "main");
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    target.toLowerCase()
  );
});

test("dirty checkout and diverged branch refuse with actual state", () => {
  const w1 = makeCheckout();
  writeFileSync(join(w1.work, "dirty.txt"), "x\n");
  const r1 = runApply([
    "--checkout",
    w1.work,
    "--target-sha",
    git(["rev-parse", "HEAD"], w1.work),
    "--is-latest",
    "true",
    "--skills-dir",
    join(w1.work, "..", "s"),
    "--receipt",
    join(w1.work, "..", "r.json"),
  ]);
  assert.equal(r1.code, 1);
  assert.equal(r1.json.reason, "dirty-checkout");

  const w2 = makeCheckout();
  const published = git(["rev-parse", "HEAD"], w2.work);
  writeFileSync(join(w2.work, "local.txt"), "local\n");
  git(["add", "-A"], w2.work);
  commitAs(w2.work, "local");
  const r2 = runApply([
    "--checkout",
    w2.work,
    "--target-sha",
    published,
    "--is-latest",
    "true",
    "--skills-dir",
    join(w2.work, "..", "s"),
    "--receipt",
    join(w2.work, "..", "r.json"),
  ]);
  assert.equal(r2.code, 1);
  assert.ok(["diverged", "revision-mismatch"].includes(r2.json.reason));
});

test("pinned older revision checks out detached and leaves main alone", () => {
  const { work } = makeCheckout();
  const old = git(["rev-parse", "HEAD"], work);
  writeFileSync(join(work, "new.txt"), "new\n");
  git(["add", "-A"], work);
  commitAs(work, "new");
  git(["push", "-q", "origin", "main"], work);
  const tip = git(["rev-parse", "HEAD"], work);
  const mainBefore = git(["rev-parse", "refs/heads/main"], work);
  assert.notEqual(old, tip);
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "pinned.json");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    old,
    "--is-latest",
    "false",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(r.code, 0);
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    old.toLowerCase()
  );
  assert.equal(git(["rev-parse", "refs/heads/main"], work), mainBefore);
  const v = (() => {
    try {
      const out = execFileSync(
        "node",
        [
          verifyReadback,
          "--dell-receipt",
          receipt,
          "--lenovo-receipt",
          receipt,
          "--target-sha",
          old,
          "--is-latest",
          "false",
        ],
        { encoding: "utf8" }
      );
      return JSON.parse(out);
    } catch (error) {
      return JSON.parse(`${error.stdout ?? ""}`);
    }
  })();
  assert.equal(v.verdict, "updated");
});

test("stale local origin ref is refreshed by the executable fetch before latest", () => {
  const made = makeCheckout();
  const { remote, work } = made;
  const root = made.root;
  // Advance the remote without touching the checkout: the local
  // origin/main ref goes stale, modelling a target branch that moved.
  const seed = join(root, "seed");
  git(["clone", "-q", remote, seed], root);
  writeFileSync(join(seed, "v2.txt"), "v2\n");
  git(["add", "-A"], seed);
  commitAs(seed, "v2");
  git(["push", "-q", "origin", "main"], seed);
  const tip = git(["rev-parse", "HEAD"], seed);
  // No manual fetch: apply-host fetches origin itself, then rolls forward
  // on main with HEAD == origin/main == target.
  const receipt = join(work, "..", "fresh.json");
  const fresh = runApply([
    "--checkout",
    work,
    "--target-sha",
    tip,
    "--is-latest",
    "true",
    "--skills-dir",
    join(work, "..", "skills"),
    "--receipt",
    receipt,
  ]);
  assert.equal(fresh.code, 0, JSON.stringify(fresh.json));
  assert.equal(fresh.json.verdict, "updated");
  assert.equal(git(["symbolic-ref", "--short", "HEAD"], work), "main");
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    tip.toLowerCase()
  );
  assert.equal(
    git(["rev-parse", "refs/remotes/origin/main"], work).toLowerCase(),
    tip.toLowerCase()
  );
});

test("stale origin masquerading as latest refuses after fetch; pinned stays explicit", () => {
  const made = makeCheckout();
  const { remote, work } = made;
  const root = made.root;
  const old = git(["rev-parse", "HEAD"], work);
  const seed = join(root, "seed");
  git(["clone", "-q", remote, seed], root);
  writeFileSync(join(seed, "v2.txt"), "v2\n");
  git(["add", "-A"], seed);
  commitAs(seed, "v2");
  git(["push", "-q", "origin", "main"], seed);
  // Local origin/main still equals the old target, but the executable fetch
  // moves it to the new tip: latest with the old target must refuse.
  const refused = runApply([
    "--checkout",
    work,
    "--target-sha",
    old,
    "--is-latest",
    "true",
    "--skills-dir",
    join(work, "..", "s"),
    "--receipt",
    join(work, "..", "r.json"),
  ]);
  assert.equal(refused.code, 1);
  assert.equal(refused.json.reason, "revision-mismatch");
  // The same old revision as an explicit pin checks out detached, leaves
  // main alone, and never claims to be latest.
  const mainBefore = git(["rev-parse", "refs/heads/main"], work);
  const pinned = runApply([
    "--checkout",
    work,
    "--target-sha",
    old,
    "--is-latest",
    "false",
    "--skills-dir",
    join(work, "..", "skills"),
    "--receipt",
    join(work, "..", "pinned.json"),
  ]);
  assert.equal(pinned.code, 0, JSON.stringify(pinned.json));
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    old.toLowerCase()
  );
  assert.equal(git(["rev-parse", "refs/heads/main"], work), mainBefore);
});

test("foreign skill install refuses ownership-conflict and is left untouched", () => {
  const { work } = makeCheckout();
  const target = git(["rev-parse", "HEAD"], work);
  const skills = join(work, "..", "skills");
  const foreign = join(skills, "t-jira");
  mkdirSync(foreign, { recursive: true });
  writeFileSync(join(foreign, "foreign.txt"), "not managed\n");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    join(work, "..", "r.json"),
  ]);
  assert.equal(r.code, 1);
  assert.equal(r.json.reason, "ownership-conflict");
  assert.equal(
    readFileSync(join(foreign, "foreign.txt"), "utf8"),
    "not managed\n"
  );
  assert.equal(existsSync(join(foreign, "runtime-manifest.json")), false);
});

test("behind main with foreign skills refuses before any checkout mutation", () => {
  const made = makeCheckout();
  const { work } = made;
  writeFileSync(join(work, "v2.txt"), "v2\n");
  git(["add", "-A"], work);
  commitAs(work, "v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const beforeHead = git(["rev-parse", "HEAD"], work);
  const beforeBranch = git(["symbolic-ref", "--short", "HEAD"], work);
  const skills = join(work, "..", "skills");
  const foreign = join(skills, "t-jira");
  mkdirSync(foreign, { recursive: true });
  writeFileSync(join(foreign, "foreign.txt"), "not managed\n");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    join(work, "..", "r.json"),
  ]);
  assert.equal(r.code, 1);
  assert.equal(r.json.reason, "ownership-conflict");
  // No checkout mutation: HEAD and branch preserved, foreign files intact.
  assert.equal(git(["rev-parse", "HEAD"], work), beforeHead);
  assert.equal(git(["symbolic-ref", "--short", "HEAD"], work), beforeBranch);
  assert.equal(
    readFileSync(join(foreign, "foreign.txt"), "utf8"),
    "not managed\n"
  );
  assert.equal(existsSync(join(foreign, "runtime-manifest.json")), false);
});

test("refuses unverified staging leftovers untouched and clean install reruns already-current", () => {
  const { work } = makeCheckout();
  writeFileSync(join(work, "v2.txt"), "v2\n");
  git(["add", "-A"], work);
  commitAs(work, "v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const skills = join(work, "..", "skills");
  mkdirSync(skills, { recursive: true });
  writeFileSync(join(skills, "stale.install-123"), "staging\n");
  writeFileSync(join(skills, "old.bak"), "staging\n");
  const receipt = join(work, "..", "dell.json");
  const refused = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(refused.code, 1);
  assert.equal(refused.json.reason, "install-failed");
  assert.match(
    refused.json.detail,
    /unverified staging or backup entries remain untouched/
  );
  assert.equal(
    readFileSync(join(skills, "stale.install-123"), "utf8"),
    "staging\n"
  );
  assert.equal(readFileSync(join(skills, "old.bak"), "utf8"), "staging\n");

  const cleanSkills = join(work, "..", "skills-clean");
  const cleanReceipt = join(work, "..", "dell-clean.json");
  const first = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    cleanSkills,
    "--receipt",
    cleanReceipt,
  ]);
  assert.equal(first.code, 0, JSON.stringify(first.json));
  assert.equal(first.json.verdict, "already-current");
  assert.ok(existsSync(join(cleanSkills, "t-jira", "runtime-manifest.json")));
  assert.deepEqual(first.json.skills.files, ["t-jira"]);
  const second = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    cleanSkills,
    "--receipt",
    cleanReceipt,
  ]);
  assert.equal(second.code, 0);
  assert.equal(second.json.verdict, "already-current");
});

test("post-update install failure reports the moved HEAD without a reset", () => {
  // Synthetic legacy checkout passes legacy target preflight, moves HEAD to
  // target, and then fails in the sole t-jira installer (missing scripts/t-jira.mjs).
  const { work } = makeLegacyCheckout();
  writeFileSync(join(work, "v2.txt"), "v2\n");
  git(["add", "-A"], work);
  commitAs(work, "v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "r.json");
  const r = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(r.code, 1);
  assert.equal(r.json.reason, "install-failed");
  // The checkout already moved: the failure surfaces the new HEAD instead
  // of hiding the mutation, and no destructive reset restores the old one.
  assert.equal(r.json.head.toLowerCase(), target.toLowerCase());
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    target.toLowerCase()
  );
  assert.equal(git(["symbolic-ref", "--short", "HEAD"], work), "main");
});
