import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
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
import {
  LEGACY_MANIFEST_SCHEMA,
  LEGACY_RETIREMENT_SCHEMA,
  LEGACY_SKILL_NAMES,
  assessLegacyProfile,
  readLegacyRollback,
  retireOwnedLegacyEntries,
} from "../../scripts/legacy-cli-jira-migration.mjs";
import {
  LEGACY_RUNTIME_FILES,
  buildExpectedManifest,
} from "../../scripts/two_host_rollout/skills-assess.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const installer = join(repoRoot, "scripts", "install-cli-jira-skills.mjs");

test("rollback receipts distinguish an unreadable path from verified restoration", () => {
  const [restored, unreadableArchive, unreadableOriginal, archived] = [
    "restored",
    "unreadable-archive",
    "unreadable-original",
    "archived",
  ].map((name) => ({ name, archivePath: join("archive", name) }));
  const onDisk = new Set([join("skills", restored.name), archived.archivePath]);
  const unreadable = new Set([
    unreadableArchive.archivePath,
    join("skills", unreadableOriginal.name),
  ]);
  const result = readLegacyRollback(
    [restored, unreadableArchive, unreadableOriginal, archived],
    "skills",
    (path) => {
      if (!onDisk.has(path))
        throw Object.assign(new Error("Fixture read error"), {
          code: unreadable.has(path) ? "EACCES" : "ENOENT",
        });
    }
  );
  assert.deepEqual(result, {
    retired: [archived],
    rolledBack: [restored],
    rollbackFailed: [unreadableArchive, unreadableOriginal, archived],
  });
});

function sha256(buf) {
  return createHash("sha256").update(buf).digest("hex");
}

const runtimeByRevision = new Map();

function buildOwnedLegacyCopy(destDir, name, revision) {
  // Export historical skill files from repository git history for an authentic v1 copy.
  const listed = execFileSync(
    "git",
    ["ls-tree", "-r", "--name-only", revision, "--", `skills/${name}`],
    { cwd: repoRoot, encoding: "utf8" }
  )
    .trim()
    .split(/\r?\n/)
    .filter(Boolean);
  mkdirSync(destDir, { recursive: true });
  for (const repoPath of listed) {
    const rel = repoPath.slice(`skills/${name}/`.length);
    const dst = join(destDir, rel);
    mkdirSync(dirname(dst), { recursive: true });
    writeFileSync(
      dst,
      execFileSync("git", ["show", `${revision}:${repoPath}`], {
        cwd: repoRoot,
      })
    );
  }
  // Install the 25 v1 runtime files matching the historical runtime-manifest.json schema.
  if (!runtimeByRevision.has(revision)) {
    runtimeByRevision.set(
      revision,
      LEGACY_RUNTIME_FILES.map((rel) => [
        rel,
        execFileSync("git", ["show", `${revision}:${rel}`], { cwd: repoRoot }),
      ])
    );
  }
  const rawHashes = {};
  for (const [rel, bytes] of runtimeByRevision.get(revision)) {
    rawHashes[rel] = sha256(bytes);
    const targetRel = rel.startsWith("docs/")
      ? rel.replace(/^docs\//, "references/")
      : rel;
    const dst = join(destDir, targetRel);
    mkdirSync(dirname(dst), { recursive: true });
    writeFileSync(dst, bytes);
  }
  const files = buildExpectedManifest(rawHashes);
  writeFileSync(
    join(destDir, "runtime-manifest.json"),
    `${JSON.stringify({ schema: LEGACY_MANIFEST_SCHEMA, files }, null, 2)}\n`
  );
}

// The parent of the retirement commit contains the complete legacy runtime.
function findHistoricalLegacyCommit() {
  const parents = execFileSync(
    "git",
    [
      "log",
      "--diff-filter=D",
      "-n",
      "1",
      "--format=%P",
      "--",
      `skills/${LEGACY_SKILL_NAMES[0]}/SKILL.md`,
    ],
    { cwd: repoRoot, encoding: "utf8" }
  ).trim();
  const sha =
    parents.split(" ")[0] ||
    execFileSync("git", ["rev-parse", "HEAD"], {
      cwd: repoRoot,
      encoding: "utf8",
    }).trim();
  assert.match(sha, /^[0-9a-f]{40,}$/i);
  return sha;
}

test("preview is read-only and classifies owned junctions, owned copies, foreign, modified, and unproven entries", (t) => {
  const root = mkdtempSync(join(tmpdir(), "t-jira-mig-prev-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const skillsDir = join(root, "skills");
  mkdirSync(skillsDir, { recursive: true });
  const legacyRev = findHistoricalLegacyCommit();

  // Synthetic checkout with a subset of cli-* on disk (plus a marker file to prove target is untouched)
  const fakeCheckout = join(root, "fake-checkout");
  const ownedJuncTarget = join(fakeCheckout, "skills", LEGACY_SKILL_NAMES[0]);
  mkdirSync(ownedJuncTarget, { recursive: true });
  writeFileSync(join(ownedJuncTarget, "SKILL.md"), "# synthetic\n");
  cpSync(
    join(repoRoot, "skills", "t-jira", "SKILL.md"),
    join(fakeCheckout, "skills", "t-jira", "SKILL.md")
  );
  symlinkSync(
    ownedJuncTarget,
    join(skillsDir, LEGACY_SKILL_NAMES[0]),
    "junction"
  );

  // Owned historical v1 copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[1]),
    LEGACY_SKILL_NAMES[1],
    legacyRev
  );

  // User-modified SKILL.md on otherwise valid v1 copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[2]),
    LEGACY_SKILL_NAMES[2],
    legacyRev
  );
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[2], "SKILL.md"),
    "# user edit\n"
  );

  // Extra user note file in otherwise valid v1 copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[3]),
    LEGACY_SKILL_NAMES[3],
    legacyRev
  );
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[3], "notes.txt"),
    "keep me\n"
  );

  // Modified runtime payload in v1 copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[4]),
    LEGACY_SKILL_NAMES[4],
    legacyRev
  );
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[4], "scripts", "jira-protocol.mjs"),
    "edited\n"
  );

  // Foreign junction pointing elsewhere
  const foreignCheckout = join(
    root,
    "elsewhere",
    "skills",
    LEGACY_SKILL_NAMES[5]
  );
  mkdirSync(foreignCheckout, { recursive: true });
  writeFileSync(join(foreignCheckout, "SKILL.md"), "# foreign\n");
  symlinkSync(
    foreignCheckout,
    join(skillsDir, LEGACY_SKILL_NAMES[5]),
    "junction"
  );

  // Foreign unmanifested dir
  mkdirSync(join(skillsDir, LEGACY_SKILL_NAMES[6]), { recursive: true });
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[6], "SKILL.md"),
    "# custom\n"
  );

  // Unproven junction: points to intended path on fakeCheckout, but fakeCheckout has no cli-* nor t-jira marker when checked against another dir
  const noMarkerCheckout = join(root, "unproven-checkout");
  const unprovenTarget = join(
    noMarkerCheckout,
    "skills",
    LEGACY_SKILL_NAMES[7]
  );
  mkdirSync(join(noMarkerCheckout, "skills"), { recursive: true });
  // Make symlink inside copy for #8 (foreign)
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[8]),
    LEGACY_SKILL_NAMES[8],
    legacyRev
  );
  symlinkSync(
    ownedJuncTarget,
    join(skillsDir, LEGACY_SKILL_NAMES[8], "sublink"),
    "junction"
  );

  const previewRun = spawnSync(
    process.execPath,
    [
      installer,
      "--target-root",
      skillsDir,
      "--legacy-checkout",
      fakeCheckout,
      "--preview",
    ],
    { cwd: repoRoot, encoding: "utf8" }
  );
  assert.equal(previewRun.status, 0, previewRun.stderr || previewRun.stdout);
  const preview = JSON.parse(previewRun.stdout);
  assert.equal(preview.preview, true);
  assert.equal(preview.ok, true);
  assert.equal(preview.tJira.action, "install");
  assert.deepEqual(
    preview.legacyMigration.retire.map((e) => e.name),
    [LEGACY_SKILL_NAMES[0], LEGACY_SKILL_NAMES[1]]
  );
  const byName = Object.fromEntries(
    preview.legacyMigration.preserve.map((e) => [e.name, e])
  );
  assert.equal(byName[LEGACY_SKILL_NAMES[2]].state, "modified");
  assert.equal(byName[LEGACY_SKILL_NAMES[3]].state, "modified");
  assert.equal(byName[LEGACY_SKILL_NAMES[4]].state, "modified");
  assert.equal(byName[LEGACY_SKILL_NAMES[5]].state, "foreign");
  assert.equal(byName[LEGACY_SKILL_NAMES[6]].state, "foreign");
  assert.equal(byName[LEGACY_SKILL_NAMES[8]].state, "foreign");
  assert.equal(existsSync(join(skillsDir, "t-jira")), false);
  assert.equal(existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0])), true);
  assert.equal(existsSync(join(root, ".t-jira-retired-legacy")), false);

  // Also prove an unproven junction (no disk/git/t-jira evidence on noMarkerCheckout) stays unproven & preserved.
  const unprovenDir = join(root, "u-skills");
  mkdirSync(unprovenDir, { recursive: true });
  symlinkSync(
    unprovenTarget,
    join(unprovenDir, LEGACY_SKILL_NAMES[7]),
    "junction"
  );
  const uPlan = assessLegacyProfile({
    skillsDir: unprovenDir,
    checkout: noMarkerCheckout,
  });
  const uEntry = uPlan.entries.find((e) => e.name === LEGACY_SKILL_NAMES[7]);
  assert.equal(uEntry.state, "unproven");
  assert.equal(uEntry.action, "preserve");
});

test("installer retires owned copies and dangling junctions outside discovery, preserves modified/foreign, and repeat does not restore", (t) => {
  const root = mkdtempSync(join(tmpdir(), "t-jira-mig-apply-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const skillsDir = join(root, "skills");
  mkdirSync(skillsDir, { recursive: true });
  const legacyRev = findHistoricalLegacyCommit();

  // Checkout whose cli-* skill dir was deleted on disk (dangling junction case)
  const intendedCheckout = join(root, "task-runner");
  const deletedTarget = join(intendedCheckout, "skills", LEGACY_SKILL_NAMES[0]);
  mkdirSync(deletedTarget, { recursive: true });
  symlinkSync(
    deletedTarget,
    join(skillsDir, LEGACY_SKILL_NAMES[0]),
    "junction"
  );
  rmSync(deletedTarget, { recursive: true, force: true });
  // Put live t-jira marker in intendedCheckout + an unrelated sibling file that must not be touched
  mkdirSync(join(intendedCheckout, "skills", "t-jira"), { recursive: true });
  cpSync(
    join(repoRoot, "skills", "t-jira", "SKILL.md"),
    join(intendedCheckout, "skills", "t-jira", "SKILL.md")
  );

  // Live owned junction into intendedCheckout/skills/<name> with SKILL.md: target file must stay untouched
  const liveTarget = join(intendedCheckout, "skills", LEGACY_SKILL_NAMES[9]);
  mkdirSync(liveTarget, { recursive: true });
  writeFileSync(join(liveTarget, "SKILL.md"), "source-checkout-untouched\n");
  symlinkSync(liveTarget, join(skillsDir, LEGACY_SKILL_NAMES[9]), "junction");

  // Owned v1 copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[1]),
    LEGACY_SKILL_NAMES[1],
    legacyRev
  );

  // User-modified copy (modified SKILL.md) + foreign copy
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[2]),
    LEGACY_SKILL_NAMES[2],
    legacyRev
  );
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[2], "SKILL.md"),
    "# local customization\n"
  );
  mkdirSync(join(skillsDir, LEGACY_SKILL_NAMES[6]), { recursive: true });
  writeFileSync(join(skillsDir, LEGACY_SKILL_NAMES[6], "custom.txt"), "keep\n");

  const run1 = spawnSync(
    process.execPath,
    [
      installer,
      "--target-root",
      skillsDir,
      "--legacy-checkout",
      intendedCheckout,
    ],
    { cwd: repoRoot, encoding: "utf8" }
  );
  assert.equal(run1.status, 0, run1.stderr || run1.stdout);
  const out1 = JSON.parse(run1.stdout);
  assert.deepEqual(out1.installed, [join(skillsDir, "t-jira")]);
  assert.deepEqual(
    out1.legacyMigration.retired.map((r) => r.name),
    [LEGACY_SKILL_NAMES[0], LEGACY_SKILL_NAMES[1], LEGACY_SKILL_NAMES[9]]
  );
  assert.equal(out1.legacyMigration.preserved.length, 2);

  // Archive exists strictly outside skillsDir and holds retired items + retirement-manifest.json
  const archiveDir = out1.legacyMigration.archiveDir;
  assert.ok(archiveDir);
  assert.equal(resolve(archiveDir).startsWith(resolve(skillsDir)), false);
  const retManifest = JSON.parse(
    readFileSync(join(archiveDir, "retirement-manifest.json"), "utf8")
  );
  assert.equal(retManifest.schema, LEGACY_RETIREMENT_SCHEMA);
  assert.equal(
    lstatSync(join(archiveDir, LEGACY_SKILL_NAMES[0])).isSymbolicLink(),
    true
  );
  assert.equal(
    existsSync(join(archiveDir, LEGACY_SKILL_NAMES[1], "SKILL.md")),
    true
  );

  // Discovery retains t-jira + preserved modified/foreign entries only; target checkout files never edited
  assert.deepEqual(
    readdirSync(skillsDir).sort(),
    [LEGACY_SKILL_NAMES[2], LEGACY_SKILL_NAMES[6], "t-jira"].sort()
  );
  assert.equal(
    readFileSync(join(liveTarget, "SKILL.md"), "utf8"),
    "source-checkout-untouched\n"
  );
  assert.equal(
    readFileSync(join(skillsDir, LEGACY_SKILL_NAMES[2], "SKILL.md"), "utf8"),
    "# local customization\n"
  );
  assert.equal(
    readFileSync(join(skillsDir, LEGACY_SKILL_NAMES[6], "custom.txt"), "utf8"),
    "keep\n"
  );

  // Repeat installer run is idempotent, reports unchanged t-jira, does NOT restore retired entries, keeps preserved entries
  const run2 = spawnSync(
    process.execPath,
    [
      installer,
      "--target-root",
      skillsDir,
      "--legacy-checkout",
      intendedCheckout,
    ],
    { cwd: repoRoot, encoding: "utf8" }
  );
  assert.equal(run2.status, 0, run2.stderr || run2.stdout);
  const out2 = JSON.parse(run2.stdout);
  assert.deepEqual(out2.unchanged, [join(skillsDir, "t-jira")]);
  assert.deepEqual(out2.legacyMigration.retired, []);
  assert.equal(out2.legacyMigration.preserved.length, 2);
  assert.deepEqual(
    readdirSync(skillsDir).sort(),
    [LEGACY_SKILL_NAMES[2], LEGACY_SKILL_NAMES[6], "t-jira"].sort()
  );
});

test("retireDir inside discovery refuses; mutation-point mismatch and failed install roll back retired entries", (t) => {
  const root = mkdtempSync(join(tmpdir(), "t-jira-mig-rb-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const skillsDir = join(root, "skills");
  mkdirSync(skillsDir, { recursive: true });
  const legacyRev = findHistoricalLegacyCommit();

  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[0]),
    LEGACY_SKILL_NAMES[0],
    legacyRev
  );
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[1]),
    LEGACY_SKILL_NAMES[1],
    legacyRev
  );

  // Reject archive dir inside skillsDir
  assert.throws(
    () =>
      retireOwnedLegacyEntries({
        skillsDir,
        retireDir: join(skillsDir, "archive-inside"),
      }),
    /outside discovery skillsDir/
  );
  assert.equal(
    existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0], "SKILL.md")),
    true
  );

  // Mutation-point TOCTOU recheck: tamper second entry after planning -> throws & rolls back first entry
  const stalePlan = assessLegacyProfile({ skillsDir });
  assert.equal(stalePlan.toRetire.length, 2);
  writeFileSync(
    join(skillsDir, LEGACY_SKILL_NAMES[1], "SKILL.md"),
    "# mutated after scan\n"
  );
  assert.throws(
    () => retireOwnedLegacyEntries({ skillsDir, assessed: stalePlan }),
    /changed at mutation point/
  );
  assert.equal(
    existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0], "SKILL.md")),
    true
  );
  assert.equal(
    readFileSync(join(skillsDir, LEGACY_SKILL_NAMES[1], "SKILL.md"), "utf8"),
    "# mutated after scan\n"
  );

  // Restore clean second copy, install with bad runtime -> foreign t-jira conflict / unreadable stage rolls back retired entries
  buildOwnedLegacyCopy(
    join(skillsDir, LEGACY_SKILL_NAMES[1]),
    LEGACY_SKILL_NAMES[1],
    legacyRev
  );
  // Pre-seed a colliding non-empty directory at skills/t-jira that refuses BEFORE retiring
  mkdirSync(join(skillsDir, "t-jira"), { recursive: true });
  writeFileSync(join(skillsDir, "t-jira", "keep.txt"), "foreign\n");
  const conflictRun = spawnSync(
    process.execPath,
    [installer, "--target-root", skillsDir],
    { cwd: repoRoot, encoding: "utf8" }
  );
  assert.notEqual(conflictRun.status, 0);
  assert.match(conflictRun.stderr, /refusing unknown destination/);
  assert.equal(
    existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0], "SKILL.md")),
    true
  );
  assert.equal(
    existsSync(join(skillsDir, LEGACY_SKILL_NAMES[1], "SKILL.md")),
    true
  );

  // Direct retire + rollback restores dangling junction as well
  rmSync(join(skillsDir, "t-jira"), { recursive: true, force: true });
  const fakeCheckout = join(root, "co");
  mkdirSync(join(fakeCheckout, "skills", "t-jira"), { recursive: true });
  cpSync(
    join(repoRoot, "skills", "t-jira", "SKILL.md"),
    join(fakeCheckout, "skills", "t-jira", "SKILL.md")
  );
  const dangling = join(fakeCheckout, "skills", LEGACY_SKILL_NAMES[2]);
  mkdirSync(dangling, { recursive: true });
  symlinkSync(dangling, join(skillsDir, LEGACY_SKILL_NAMES[2]), "junction");
  rmSync(dangling, { recursive: true, force: true });

  const res = retireOwnedLegacyEntries({ skillsDir, checkout: fakeCheckout });
  assert.equal(res.retired.length, 3);
  assert.equal(existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0])), false);
  res.rollback();
  assert.equal(
    existsSync(join(skillsDir, LEGACY_SKILL_NAMES[0], "SKILL.md")),
    true
  );
  assert.equal(
    lstatSync(join(skillsDir, LEGACY_SKILL_NAMES[2])).isSymbolicLink(),
    true
  );
  assert.equal(
    readlinkSync(join(skillsDir, LEGACY_SKILL_NAMES[2])).length > 0,
    true
  );
});
