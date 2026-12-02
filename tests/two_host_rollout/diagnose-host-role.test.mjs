import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import {
  LEGACY_RUNTIME_FILES,
  LEGACY_SKILL_NAMES,
} from "../../scripts/two_host_rollout/skills-assess.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const diagnose = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "diagnose-checkouts.mjs"
);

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

function makeCheckout() {
  const root = mkdtempSync(join(tmpdir(), "two-host-diag-role-"));
  const remote = join(root, "origin.git");
  git(["init", "--bare", "--initial-branch=main", "-q", remote], root);
  const work = join(root, "work");
  git(["clone", "-q", remote, work], root);
  git(["checkout", "-q", "-b", "main"], work);
  for (const relative of LEGACY_RUNTIME_FILES) {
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

function run(args) {
  try {
    const out = execFileSync("node", [diagnose, ...args], { encoding: "utf8" });
    return { code: 0, json: JSON.parse(out) };
  } catch (error) {
    const text = `${error.stdout ?? ""}`;
    return {
      code: error.status ?? 1,
      json: JSON.parse(text.trim().split("\n").pop()),
    };
  }
}

test("cli: host-label dell skips t-jira requirement while lenovo validates it and legacy preserves legacy validation", () => {
  const { work, root } = makeCheckout();
  const sources = {
    "SKILL.md": "skills/t-jira/SKILL.md",
    "scripts/resolve.ps1": "skills/t-jira/scripts/resolve.ps1",
    "scripts/t-jira.mjs": "scripts/t-jira.mjs",
  };
  for (const path of Object.values(sources)) {
    mkdirSync(dirname(join(work, path)), { recursive: true });
    writeFileSync(join(work, path), path);
  }
  git(["add", "-A"], work);
  commitAs(work, "t-jira");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  const emptySkills = join(root, "skills-empty");

  const dellMissing = run([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    emptySkills,
    "--host-label",
    "dell",
  ]);
  assert.equal(dellMissing.code, 0, JSON.stringify(dellMissing.json));
  assert.equal(dellMissing.json.host, "dell");
  assert.equal(dellMissing.json.checkouts[0].skills.state, "current");
  assert.deepEqual(dellMissing.json.checkouts[0].skills.perSkill, []);
  assert.equal(
    dellMissing.json.checkouts[0].skills.detail,
    "t-jira not required on dell"
  );
  assert.equal(dellMissing.json.checkouts[0].skills.legacy.length, 10);
  assert.equal(dellMissing.json.checkouts[0].status, "ready");

  const lenovoMissing = run([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    emptySkills,
    "--host-label",
    "lenovo",
  ]);
  assert.equal(lenovoMissing.code, 0, JSON.stringify(lenovoMissing.json));
  assert.equal(lenovoMissing.json.host, "lenovo");
  assert.equal(lenovoMissing.json.checkouts[0].skills.state, "missing");
  assert.deepEqual(
    lenovoMissing.json.checkouts[0].skills.perSkill.map((s) => s.name),
    ["t-jira"]
  );
  assert.equal(lenovoMissing.json.checkouts[0].skills.legacy.length, 10);

  // Incomplete t-jira runtime in checkout: lenovo reports runtime-incomplete/unknown, dell stays ready.
  git(["rm", "-q", "scripts/t-jira.mjs"], work);
  commitAs(work, "drop t-jira entry");
  git(["push", "-q", "origin", "main"], work);
  const brokenTarget = git(["rev-parse", "HEAD"], work);
  const dellBroken = run([
    "--checkout",
    work,
    "--target-sha",
    brokenTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    emptySkills,
    "--host-label",
    "dell",
  ]);
  assert.equal(dellBroken.code, 0, JSON.stringify(dellBroken.json));
  assert.equal(dellBroken.json.checkouts[0].skills.state, "current");
  assert.equal(dellBroken.json.checkouts[0].status, "ready");

  const lenovoBroken = run([
    "--checkout",
    work,
    "--target-sha",
    brokenTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    emptySkills,
    "--host-label",
    "lenovo",
  ]);
  assert.equal(lenovoBroken.code, 1);
  assert.equal(
    lenovoBroken.json.checkouts[0].skills.state,
    "runtime-incomplete"
  );
  assert.equal(lenovoBroken.json.checkouts[0].status, "unknown");
  assert.equal(lenovoBroken.json.checkouts[0].reason, "runtime-incomplete");

  // Legacy revision on Dell still enforces legacy skill validation.
  const legacy = makeCheckout();
  const legacyTarget = git(["rev-parse", "HEAD"], legacy.work);
  const conflictSkills = join(legacy.root, "legacy-conflict");
  mkdirSync(join(conflictSkills, LEGACY_SKILL_NAMES[0]), { recursive: true });
  writeFileSync(
    join(conflictSkills, LEGACY_SKILL_NAMES[0], "foreign.txt"),
    "foreign\n"
  );
  const dellLegacy = run([
    "--checkout",
    legacy.work,
    "--target-sha",
    legacyTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    conflictSkills,
    "--host-label",
    "dell",
  ]);
  assert.equal(dellLegacy.code, 1);
  assert.equal(dellLegacy.json.checkouts[0].skills.state, "ownership-conflict");
  assert.equal(dellLegacy.json.checkouts[0].skills.perSkill.length, 10);
  assert.equal(dellLegacy.json.checkouts[0].status, "not-ready");
});

test("cli: diagnose previews legacyMigration read-only on t-jira checkouts", (t) => {
  const { work, root } = makeCheckout();
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const sources = {
    "SKILL.md": "skills/t-jira/SKILL.md",
    "scripts/resolve.ps1": "skills/t-jira/scripts/resolve.ps1",
    "scripts/t-jira.mjs": "scripts/t-jira.mjs",
  };
  for (const path of Object.values(sources)) {
    mkdirSync(dirname(join(work, path)), { recursive: true });
    writeFileSync(join(work, path), path);
  }
  git(["add", "-A"], work);
  commitAs(work, "t-jira");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);

  const skills = join(root, "skills-mixed");
  mkdirSync(skills, { recursive: true });
  const juncTarget = join(work, "skills", LEGACY_SKILL_NAMES[0]);
  mkdirSync(juncTarget, { recursive: true });
  symlinkSync(juncTarget, join(skills, LEGACY_SKILL_NAMES[0]), "junction");
  rmSync(juncTarget, { recursive: true, force: true });
  mkdirSync(join(skills, LEGACY_SKILL_NAMES[1]), { recursive: true });
  writeFileSync(join(skills, LEGACY_SKILL_NAMES[1], "custom.txt"), "keep\n");

  const r = run([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--host-label",
    "dell",
  ]);
  assert.equal(r.code, 0, JSON.stringify(r.json));
  const lm = r.json.checkouts[0].skills.legacyMigration;
  assert.equal(lm.preview, true);
  assert.deepEqual(
    lm.retire.map((e) => e.name),
    [LEGACY_SKILL_NAMES[0]]
  );
  assert.deepEqual(
    lm.preserve.map((e) => e.name),
    [LEGACY_SKILL_NAMES[1]]
  );
  assert.equal(existsSync(join(root, ".t-jira-retired-legacy")), false);
});
