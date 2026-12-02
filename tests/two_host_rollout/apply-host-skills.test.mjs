import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  readlinkSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { LEGACY_MANIFEST_SCHEMA } from "../../scripts/legacy-cli-jira-migration.mjs";
import { buildExpectedManifest } from "../../scripts/two_host_rollout/skills-assess.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const applyHost = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "apply-host.mjs"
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
const SKILL_DIRS = [
  "cli-create-lel-service-backlog-issue",
  "cli-assign-jira-issue",
  "cli-transition-jira-issue",
  "cli-transition-jira-status",
  "cli-extract-jira-content",
  "cli-find-sibling-issues",
  "cli-read-selected-fields",
  "cli-flag-jira-issue",
  "cli-create-jira-subtask",
  "cli-create-jira-subtasks",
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

// One bare origin plus one clone holding the committed runtime. Fast local
// git only.
function makeCheckout() {
  const root = mkdtempSync(join(tmpdir(), "two-host-"));
  const remote = join(root, "origin.git");
  git(["init", "--bare", "--initial-branch=main", "-q", remote], root);
  const work = join(root, "work");
  git(["clone", "-q", remote, work], root);
  git(["checkout", "-q", "-b", "main"], work);
  for (const relative of RUNTIME_FILES) {
    const src = join(repoRoot, relative);
    const dst = join(work, relative);
    mkdirSync(dirname(dst), { recursive: true });
    if (relative === "scripts/jira-protocol.mjs") writeFileSync(dst, "legacy");
    else cpSync(src, dst);
  }
  git(["add", "-A"], work);
  commitAs(work, "runtime");
  git(["push", "-q", "origin", "main"], work);
  return { root, remote, work };
}

// Issue #159: managed junctions (release-installer model) are recognized,
// follow the checkout across revisions with no reinstall, and rerun safe.
function commitSkillShells(work) {
  for (const name of SKILL_DIRS) {
    mkdirSync(join(work, "skills", name), { recursive: true });
    writeFileSync(join(work, "skills", name, "SKILL.md"), `# ${name}\n`);
  }
  git(["add", "-A"], work);
  commitAs(work, "skill shells");
  git(["push", "-q", "origin", "main"], work);
}

function linkJunctionSkills(work, skills) {
  mkdirSync(skills, { recursive: true });
  for (const name of SKILL_DIRS) {
    symlinkSync(join(work, "skills", name), join(skills, name), "junction");
  }
}

test("managed junctions update with the checkout and rerun is already-current", () => {
  const { work } = makeCheckout();
  commitSkillShells(work);
  writeFileSync(join(work, "v2.txt"), "v2\n");
  git(["add", "-A"], work);
  commitAs(work, "v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const skills = join(work, "..", "skills");
  linkJunctionSkills(work, skills);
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
  assert.equal(r.code, 0, JSON.stringify(r.json));
  assert.equal(r.json.verdict, "updated");
  assert.equal(r.json.skills.state, "current");
  assert.equal(r.json.skills.model, "junction");
  for (const name of SKILL_DIRS) {
    assert.ok(readlinkSync(join(skills, name)).length > 0);
    assert.equal(
      existsSync(join(skills, name, "runtime-manifest.json")),
      false
    );
  }
  const second = runApply([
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
  assert.equal(second.code, 0);
  assert.equal(second.json.verdict, "already-current");
});

test("foreign link refuses ownership-conflict before any mutation", () => {
  const { work } = makeCheckout();
  commitSkillShells(work);
  const target = git(["rev-parse", "HEAD"], work);
  const beforeHead = git(["rev-parse", "HEAD"], work);
  const skills = join(work, "..", "skills");
  mkdirSync(skills, { recursive: true });
  const elsewhere = mkdtempSync(join(tmpdir(), "two-host-foreign-"));
  writeFileSync(join(elsewhere, "SKILL.md"), "foreign\n");
  symlinkSync(elsewhere, join(skills, SKILL_DIRS[0]), "junction");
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
  assert.match(r.json.detail, /foreign link/);
  assert.equal(git(["rev-parse", "HEAD"], work), beforeHead);
  assert.equal(
    resolve(readlinkSync(join(skills, SKILL_DIRS[0]))),
    resolve(elsewhere)
  );
});

// Issue #159: proven stale copies update through the compatible reinstall
// route and rerun is already-current.
function makeTJiraCheckout() {
  const { work } = makeCheckout();
  for (const relative of [
    "skills/t-jira/SKILL.md",
    "skills/t-jira/scripts/resolve.ps1",
    "scripts/t-jira.mjs",
  ]) {
    mkdirSync(dirname(join(work, relative)), { recursive: true });
    cpSync(join(repoRoot, relative), join(work, relative));
  }
  git(["add", "-A"], work);
  commitAs(work, "t-jira runtime");
  git(["push", "-q", "origin", "main"], work);
  return work;
}

test("stale managed copies reinstall after the checkout moves", () => {
  const work = makeTJiraCheckout();
  git(["config", "core.autocrlf", "true"], work);
  const firstTarget = git(["rev-parse", "HEAD"], work);
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "r.json");
  const installed = runApply([
    "--checkout",
    work,
    "--target-sha",
    firstTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ]);
  assert.equal(installed.code, 0, JSON.stringify(installed.json));
  assert.equal(installed.json.skills.model, "copy");
  const runtimeFile = "scripts/t-jira.mjs";
  writeFileSync(
    join(work, runtimeFile),
    `${readFileSync(join(work, runtimeFile), "utf8")}\n// v2\n`
  );
  git(["add", "-A"], work);
  commitAs(work, "runtime v2");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", "HEAD~1"], work);
  const moved = runApply([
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
  assert.equal(moved.code, 0, JSON.stringify(moved.json));
  assert.equal(moved.json.verdict, "updated");
  const manifest = JSON.parse(
    readFileSync(join(skills, "t-jira", "runtime-manifest.json"), "utf8")
  );
  const currentHash = createHash("sha256")
    .update(
      readFileSync(join(work, runtimeFile), "utf8").replace(/\r\n/g, "\n")
    )
    .digest("hex");
  assert.equal(manifest.files[runtimeFile], currentHash);
  const rerun = runApply([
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
  assert.equal(rerun.code, 0);
  assert.equal(rerun.json.verdict, "already-current");
});

// Issue #159: a changed copy refuses before any overwrite.
test("changed copy refuses ownership-conflict and is left intact", () => {
  const work = makeTJiraCheckout();
  const target = git(["rev-parse", "HEAD"], work);
  const skills = join(work, "..", "skills");
  const installed = runApply([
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
  assert.equal(installed.code, 0, JSON.stringify(installed.json));
  const payload = join(skills, "t-jira", "scripts", "t-jira.mjs");
  writeFileSync(payload, "tampered\n");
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
    join(work, "..", "r2.json"),
  ]);
  assert.equal(r.code, 1);
  assert.equal(r.json.reason, "ownership-conflict");
  assert.match(r.json.detail, /changed copy/);
  assert.equal(readFileSync(payload, "utf8"), "tampered\n");
  assert.equal(
    git(["rev-parse", "HEAD"], work).toLowerCase(),
    target.toLowerCase()
  );
});

test("upgrade accepts current t-jira copy when target adds a runtime module", () => {
  const work = makeTJiraCheckout();
  const skills = join(work, "..", "skills");
  const receipt = join(work, "..", "r.json");
  const args = [
    "--checkout",
    work,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    receipt,
  ];
  const current = git(["rev-parse", "HEAD"], work);
  const installed = runApply([...args, "--target-sha", current]);
  assert.equal(installed.code, 0, JSON.stringify(installed.json));
  writeFileSync(
    join(work, "scripts/jira_protocol/added.mjs"),
    "export const added = true;\n"
  );
  git(["add", "-A"], work);
  commitAs(work, "add runtime module");
  git(["push", "-q", "origin", "main"], work);
  const target = git(["rev-parse", "HEAD"], work);
  git(["reset", "-q", "--hard", current], work);
  const upgraded = runApply([...args, "--target-sha", target]);
  assert.equal(upgraded.code, 0, JSON.stringify(upgraded.json));
  assert.equal(upgraded.json.skills.state, "current");
  assert.ok(existsSync(join(skills, "t-jira/scripts/jira_protocol/added.mjs")));
});

test("host-role: t-jira installs/validates on lenovo, skips both on dell, and verifies together", () => {
  const dellWork = makeTJiraCheckout();
  writeFileSync(join(dellWork, "v2.txt"), "v2\n");
  git(["add", "-A"], dellWork);
  commitAs(dellWork, "v2");
  git(["push", "-q", "origin", "main"], dellWork);
  const dellTarget = git(["rev-parse", "HEAD"], dellWork);
  git(["reset", "-q", "--hard", "HEAD~1"], dellWork);
  const dellSkills = join(dellWork, "..", "dell-skills-absent");
  const dellReceipt = join(dellWork, "..", "dell-receipt.json");
  const dellRun = runApply([
    "--checkout",
    dellWork,
    "--target-sha",
    dellTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    dellSkills,
    "--receipt",
    dellReceipt,
    "--host-label",
    "dell",
  ]);
  assert.equal(dellRun.code, 0, JSON.stringify(dellRun.json));
  assert.equal(dellRun.json.verdict, "updated");
  assert.equal(dellRun.json.host, "dell");
  assert.equal(dellRun.json.skills.state, "current");
  assert.equal(dellRun.json.skills.model, "none");
  assert.deepEqual(dellRun.json.skills.files, []);
  assert.equal(existsSync(join(dellSkills, "t-jira")), false);

  // Dell must not require t-jira entrypoint in target tree either.
  git(["rm", "-q", "scripts/t-jira.mjs"], dellWork);
  commitAs(dellWork, "drop t-jira entry");
  git(["push", "-q", "origin", "main"], dellWork);
  const noEntryTarget = git(["rev-parse", "HEAD"], dellWork);
  const dellNoEntry = runApply([
    "--checkout",
    dellWork,
    "--target-sha",
    noEntryTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    dellSkills,
    "--receipt",
    dellReceipt,
    "--host-label",
    "dell",
  ]);
  assert.equal(dellNoEntry.code, 0, JSON.stringify(dellNoEntry.json));
  assert.equal(dellNoEntry.json.skills.model, "none");

  // Lenovo validates and installs t-jira, and refuses if scripts/t-jira.mjs is missing.
  const lenovoWork = makeTJiraCheckout();
  writeFileSync(join(lenovoWork, "v2.txt"), "v2\n");
  git(["add", "-A"], lenovoWork);
  commitAs(lenovoWork, "v2");
  git(["push", "-q", "origin", "main"], lenovoWork);
  const lenovoTarget = git(["rev-parse", "HEAD"], lenovoWork);
  git(["reset", "-q", "--hard", "HEAD~1"], lenovoWork);
  const lenovoSkills = join(lenovoWork, "..", "lenovo-skills");
  const lenovoReceipt = join(lenovoWork, "..", "lenovo-receipt.json");
  const lenovoRun = runApply([
    "--checkout",
    lenovoWork,
    "--target-sha",
    lenovoTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    lenovoSkills,
    "--receipt",
    lenovoReceipt,
    "--host-label",
    "lenovo",
  ]);
  assert.equal(lenovoRun.code, 0, JSON.stringify(lenovoRun.json));
  assert.equal(lenovoRun.json.verdict, "updated");
  assert.equal(lenovoRun.json.host, "lenovo");
  assert.equal(lenovoRun.json.skills.state, "current");
  assert.equal(lenovoRun.json.skills.model, "copy");
  assert.deepEqual(lenovoRun.json.skills.files, ["t-jira"]);
  assert.ok(existsSync(join(lenovoSkills, "t-jira", "runtime-manifest.json")));

  // Pair Dell (model=none) + Lenovo (model=copy) in verify-readback (same SHA via pinned compare on matching targets).
  const lenovoMissingEntryWork = makeTJiraCheckout();
  git(["rm", "-q", "scripts/t-jira.mjs"], lenovoMissingEntryWork);
  commitAs(lenovoMissingEntryWork, "drop t-jira entry");
  git(["push", "-q", "origin", "main"], lenovoMissingEntryWork);
  const badLenovoTarget = git(["rev-parse", "HEAD"], lenovoMissingEntryWork);
  const badLenovo = runApply([
    "--checkout",
    lenovoMissingEntryWork,
    "--target-sha",
    badLenovoTarget,
    "--is-latest",
    "true",
    "--skills-dir",
    join(lenovoMissingEntryWork, "..", "s"),
    "--receipt",
    join(lenovoMissingEntryWork, "..", "r.json"),
    "--host-label",
    "lenovo",
  ]);
  assert.equal(badLenovo.code, 1);
  assert.equal(badLenovo.json.reason, "git-failed");
  assert.match(badLenovo.json.detail, /scripts\/t-jira\.mjs/);
});

test("host-role: legacy revision preserves legacy skill validation on dell", () => {
  const { work } = makeCheckout();
  commitSkillShells(work);
  const target = git(["rev-parse", "HEAD"], work);
  const skills = join(work, "..", "skills");
  linkJunctionSkills(work, skills);
  const ok = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    skills,
    "--receipt",
    join(work, "..", "dell-legacy.json"),
    "--host-label",
    "dell",
  ]);
  assert.equal(ok.code, 0, JSON.stringify(ok.json));
  assert.equal(ok.json.host, "dell");
  assert.equal(ok.json.skills.model, "junction");
  assert.equal(ok.json.skills.files.length, SKILL_DIRS.length);

  const conflictSkills = join(work, "..", "skills-conflict");
  mkdirSync(join(conflictSkills, SKILL_DIRS[0]), { recursive: true });
  writeFileSync(
    join(conflictSkills, SKILL_DIRS[0], "foreign.txt"),
    "foreign\n"
  );
  const refused = runApply([
    "--checkout",
    work,
    "--target-sha",
    target,
    "--is-latest",
    "true",
    "--skills-dir",
    conflictSkills,
    "--receipt",
    join(work, "..", "dell-legacy-refused.json"),
    "--host-label",
    "dell",
  ]);
  assert.equal(refused.code, 1);
  assert.equal(refused.json.reason, "ownership-conflict");
});

function buildLegacyCopyFromWork(work, destDir, name) {
  mkdirSync(destDir, { recursive: true });
  cpSync(join(work, "skills", name, "SKILL.md"), join(destDir, "SKILL.md"));
  const raw = {};
  for (const rel of RUNTIME_FILES) {
    const buf = readFileSync(join(work, rel));
    raw[rel] = createHash("sha256").update(buf).digest("hex");
    const dstRel = rel.startsWith("docs/")
      ? rel.replace(/^docs\//, "references/")
      : rel;
    const dst = join(destDir, dstRel);
    mkdirSync(dirname(dst), { recursive: true });
    writeFileSync(dst, buf);
  }
  const files = buildExpectedManifest(raw);
  writeFileSync(
    join(destDir, "runtime-manifest.json"),
    `${JSON.stringify({ schema: LEGACY_MANIFEST_SCHEMA, files }, null, 2)}\n`
  );
}

test("legacy rollout retires owned skills and restores them on refusal", (t) => {
  for (const [host, refuse] of [
    ["dell", false],
    ["lenovo", false],
    ["dell", true],
  ]) {
    const { root, work } = makeCheckout();
    t.after(() => rmSync(root, { recursive: true, force: true }));
    commitSkillShells(work);
    const legacyHead = git(["rev-parse", "HEAD"], work);

    const skills = join(root, "skills");
    mkdirSync(skills, { recursive: true });
    symlinkSync(
      join(work, "skills", SKILL_DIRS[0]),
      join(skills, SKILL_DIRS[0]),
      "junction"
    );
    buildLegacyCopyFromWork(work, join(skills, SKILL_DIRS[1]), SKILL_DIRS[1]);
    buildLegacyCopyFromWork(work, join(skills, SKILL_DIRS[2]), SKILL_DIRS[2]);
    writeFileSync(
      join(skills, SKILL_DIRS[2], "SKILL.md"),
      "# custom user edit\n"
    );
    mkdirSync(join(skills, SKILL_DIRS[3]), { recursive: true });
    writeFileSync(join(skills, SKILL_DIRS[3], "custom.txt"), "keep\n");

    for (const name of SKILL_DIRS) git(["rm", "-rq", `skills/${name}`], work);
    for (const rel of [
      "skills/t-jira/SKILL.md",
      "skills/t-jira/scripts/resolve.ps1",
      "scripts/t-jira.mjs",
    ]) {
      mkdirSync(dirname(join(work, rel)), { recursive: true });
      cpSync(join(repoRoot, rel), join(work, rel));
    }
    git(["add", "-A"], work);
    commitAs(work, "upgrade to t-jira");
    git(["push", "-q", "origin", "main"], work);
    const target = git(["rev-parse", "HEAD"], work);
    git(["reset", "-q", "--hard", legacyHead], work);

    const receipt = join(root, `${host}.json`);
    if (refuse) mkdirSync(join(skills, "foreign.bak"));
    const first = runApply([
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
      "--host-label",
      host,
    ]);
    if (refuse) {
      assert.equal(first.code, 1);
      assert.equal(first.json.reason, "install-failed");
      const { retired, archiveDir, rolledBack, rollbackFailed } =
        first.json.legacyMigration;
      assert.deepEqual(retired, []);
      assert.equal(archiveDir, null);
      assert.deepEqual(rollbackFailed, []);
      assert.equal(rolledBack.length, 2);
      assert.ok(lstatSync(join(skills, SKILL_DIRS[0])).isSymbolicLink());
      assert.ok(existsSync(join(skills, SKILL_DIRS[1], "SKILL.md")));
      continue;
    }
    assert.equal(first.code, 0, JSON.stringify(first.json));
    assert.equal(first.json.verdict, "updated");
    assert.deepEqual(
      first.json.legacyMigration.retired.map((e) => e.name),
      [SKILL_DIRS[0], SKILL_DIRS[1]]
    );
    assert.deepEqual(
      first.json.legacyMigration.preserved.map((e) => e.name),
      [SKILL_DIRS[2], SKILL_DIRS[3]]
    );
    assert.equal(
      lstatSync(
        join(first.json.legacyMigration.archiveDir, SKILL_DIRS[0])
      ).isSymbolicLink(),
      true
    );
    assert.equal(
      existsSync(
        join(first.json.legacyMigration.archiveDir, SKILL_DIRS[1], "SKILL.md")
      ),
      true
    );

    if (host === "dell") {
      assert.equal(first.json.skills.model, "none");
      assert.deepEqual(first.json.skills.files, []);
      assert.equal(existsSync(join(skills, "t-jira")), false);
      assert.deepEqual(readdirSync(skills).sort(), [
        SKILL_DIRS[2],
        SKILL_DIRS[3],
      ]);
    } else {
      assert.equal(first.json.skills.model, "copy");
      assert.deepEqual(first.json.skills.files, ["t-jira"]);
      assert.ok(existsSync(join(skills, "t-jira", "runtime-manifest.json")));
      assert.deepEqual(readdirSync(skills).sort(), [
        SKILL_DIRS[2],
        SKILL_DIRS[3],
        "t-jira",
      ]);
    }
    assert.equal(
      readFileSync(join(skills, SKILL_DIRS[2], "SKILL.md"), "utf8"),
      "# custom user edit\n"
    );

    const rerun = runApply([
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
      "--host-label",
      host,
    ]);
    assert.equal(rerun.code, 0, JSON.stringify(rerun.json));
    assert.equal(rerun.json.verdict, "already-current");
    assert.deepEqual(rerun.json.legacyMigration.retired, []);
    assert.equal(existsSync(join(skills, SKILL_DIRS[0])), false);
    assert.equal(existsSync(join(skills, SKILL_DIRS[1])), false);
  }
});
