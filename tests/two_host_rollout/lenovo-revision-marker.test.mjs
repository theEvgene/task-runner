import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  cpSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { after, test } from "node:test";
import { pinLenovoRevisionMarker } from "../../scripts/two_host_rollout/worker-handoff.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const applyHost = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "apply-host.mjs"
);

function git(cwd, args) {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

const tempRoots = [];
after(() => {
  for (const dir of tempRoots) {
    rmSync(dir, { recursive: true, force: true });
  }
});

function makeFixture() {
  const root = mkdtempSync(join(tmpdir(), "tr-rev-marker-"));
  tempRoots.push(root);
  const remote = join(root, "remote.git");
  const work = join(root, "work");
  const checkout = join(root, "task-runner");
  const skills = join(root, "skills");
  mkdirSync(remote, { recursive: true });
  mkdirSync(work, { recursive: true });
  mkdirSync(skills, { recursive: true });
  git(remote, ["init", "--bare"]);
  git(work, ["init", "-b", "main"]);
  git(work, ["config", "user.email", "test@example.com"]);
  git(work, ["config", "user.name", "Test"]);
  for (const rel of [
    "scripts/install-cli-jira-skills.mjs",
    "scripts/t-jira.mjs",
    "scripts/t-jira-otpauth-vendor.mjs",
    "scripts/jira_protocol",
    "skills/t-jira",
  ]) {
    const dest = join(work, rel);
    mkdirSync(dirname(dest), { recursive: true });
    cpSync(join(repoRoot, rel), dest, { recursive: true });
  }
  writeFileSync(join(work, "version.txt"), "v1\n");
  git(work, ["add", "."]);
  git(work, ["commit", "-m", "v1"]);
  git(work, ["remote", "add", "origin", remote]);
  git(work, ["push", "-u", "origin", "main"]);
  const sha1 = git(work, ["rev-parse", "HEAD"]);
  git(root, ["clone", "-b", "main", remote, checkout]);
  function advanceToV2() {
    writeFileSync(join(work, "version.txt"), "v2\n");
    git(work, ["add", "version.txt"]);
    git(work, ["commit", "-m", "v2"]);
    git(work, ["push", "origin", "main"]);
    return git(work, ["rev-parse", "HEAD"]);
  }
  return { root, checkout: resolve(checkout), skills, sha1, advanceToV2 };
}

function runApply(checkout, sha, skills, receipt) {
  return spawnSync(
    process.execPath,
    [
      applyHost,
      "--checkout",
      checkout,
      "--target-sha",
      sha,
      "--is-latest",
      "true",
      "--skills-dir",
      skills,
      "--receipt",
      receipt,
      "--host-label",
      "lenovo",
    ],
    { encoding: "utf8" }
  );
}

test("consecutive latest Lenovo rollouts write and update lenovo-worker-revision/1", () => {
  const { root, checkout, skills, sha1, advanceToV2 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  const r1 = runApply(checkout, sha1, skills, join(root, "r1.json"));
  assert.equal(r1.status, 0, r1.stderr);
  const m1 = JSON.parse(readFileSync(marker, "utf8"));
  assert.equal(m1.schema, "lenovo-worker-revision/1");
  assert.equal(m1.head, sha1);
  assert.equal(m1.checkout, checkout);

  const sha2 = advanceToV2();
  const r2 = runApply(checkout, sha2, skills, join(root, "r2.json"));
  assert.equal(r2.status, 0, r2.stderr);
  const m2 = JSON.parse(readFileSync(marker, "utf8"));
  assert.equal(m2.schema, "lenovo-worker-revision/1");
  assert.equal(m2.head, sha2);
  assert.notEqual(m1.head, m2.head);
});

test("foreign marker file is refused without overwriting", () => {
  const { root, checkout, skills, advanceToV2 } = makeFixture();
  const sha2 = advanceToV2();
  const marker = join(root, "task-runner.worker-revision.json");
  writeFileSync(marker, '{"schema":"foreign/1"}\n');
  const res = runApply(checkout, sha2, skills, join(root, "r.json"));
  assert.equal(res.status, 1);
  const body = JSON.parse(res.stdout);
  assert.equal(body.verdict, "refused");
  assert.equal(body.reason, "revision-marker-failed");
  assert.equal(readFileSync(marker, "utf8"), '{"schema":"foreign/1"}\n');
});

test("non-file marker path refuses before reporting success", () => {
  const { root, checkout, skills, advanceToV2 } = makeFixture();
  const sha2 = advanceToV2();
  const marker = join(root, "task-runner.worker-revision.json");
  mkdirSync(marker, { recursive: true });
  const res = runApply(checkout, sha2, skills, join(root, "r.json"));
  assert.equal(res.status, 1);
  const body = JSON.parse(res.stdout);
  assert.equal(body.verdict, "refused");
  assert.equal(body.reason, "revision-marker-failed");
});

test("empty checkout in marker is refused; Windows case-different checkout is accepted", () => {
  const { root, checkout, skills, advanceToV2 } = makeFixture();
  const sha2 = advanceToV2();
  const marker = join(root, "task-runner.worker-revision.json");
  writeFileSync(
    marker,
    JSON.stringify({ schema: "lenovo-worker-revision/1", checkout: "" }) + "\n"
  );
  const bad = runApply(checkout, sha2, skills, join(root, "r-bad.json"));
  assert.equal(bad.status, 1);
  assert.equal(JSON.parse(bad.stdout).reason, "revision-marker-failed");

  const otherCheckout = join(root, "other-checkout");
  mkdirSync(otherCheckout, { recursive: true });
  const otherPayload =
    JSON.stringify({
      schema: "lenovo-worker-revision/1",
      checkout: otherCheckout,
    }) + "\n";
  writeFileSync(marker, otherPayload);
  const badOther = runApply(checkout, sha2, skills, join(root, "r-other.json"));
  assert.equal(badOther.status, 1);
  assert.equal(readFileSync(marker, "utf8"), otherPayload);

  if (process.platform === "win32") {
    const drivelessPayload =
      JSON.stringify({
        schema: "lenovo-worker-revision/1",
        checkout: checkout.slice(2),
      }) + "\n";
    writeFileSync(marker, drivelessPayload);
    const badDrive = runApply(
      checkout,
      sha2,
      skills,
      join(root, "r-driveless.json")
    );
    assert.equal(badDrive.status, 1);
    assert.equal(readFileSync(marker, "utf8"), drivelessPayload);

    writeFileSync(
      marker,
      JSON.stringify({
        schema: "lenovo-worker-revision/1",
        checkout: checkout.toUpperCase(),
      }) + "\n"
    );
    const ok = runApply(checkout, sha2, skills, join(root, "r-ok.json"));
    assert.equal(ok.status, 0, ok.stderr);
    assert.equal(JSON.parse(readFileSync(marker, "utf8")).head, sha2);
  }
});

test("receipt path matching worker revision marker is refused before mutation", () => {
  const { root, checkout, skills, advanceToV2 } = makeFixture();
  const sha2 = advanceToV2();
  const marker = join(root, "task-runner.worker-revision.json");
  writeFileSync(marker, '{"schema":"lenovo-worker-revision/1","keep":true}\n');
  const res = runApply(checkout, sha2, skills, marker);
  assert.equal(res.status, 2);
  assert.equal(
    readFileSync(marker, "utf8"),
    '{"schema":"lenovo-worker-revision/1","keep":true}\n'
  );

  if (process.platform === "win32") {
    const junc = join(root, "root-junction");
    symlinkSync(root, junc, "junction");
    try {
      const viaJunc = join(junc, "task-runner.worker-revision.json");
      const rj = runApply(checkout, sha2, skills, viaJunc);
      assert.equal(rj.status, 2);
      assert.equal(
        readFileSync(marker, "utf8"),
        '{"schema":"lenovo-worker-revision/1","keep":true}\n'
      );
    } finally {
      rmSync(junc, { force: true });
    }
  }

  const hardlinkReceipt = join(root, "r-hardlink.json");
  linkSync(marker, hardlinkReceipt);
  const rh = runApply(checkout, sha2, skills, hardlinkReceipt);
  assert.equal(rh.status, 2);
  assert.equal(
    readFileSync(marker, "utf8"),
    '{"schema":"lenovo-worker-revision/1","keep":true}\n'
  );
});

test("checkout passed via renamed Windows junction updates physical marker", () => {
  if (process.platform !== "win32") return;
  const { root, checkout, skills, sha1, advanceToV2 } = makeFixture();
  const physMarker = join(root, "task-runner.worker-revision.json");
  const r1 = runApply(checkout, sha1, skills, join(root, "r1.json"));
  assert.equal(r1.status, 0, r1.stderr);
  assert.equal(JSON.parse(readFileSync(physMarker, "utf8")).head, sha1);

  const aliasCheckout = join(root, "alias-checkout");
  symlinkSync(checkout, aliasCheckout, "junction");
  try {
    const sha2 = advanceToV2();
    const r2 = runApply(aliasCheckout, sha2, skills, join(root, "r2.json"));
    assert.equal(r2.status, 0, r2.stderr);
    const updated = JSON.parse(readFileSync(physMarker, "utf8"));
    assert.equal(updated.head, sha2);
    assert.equal(updated.checkout.toLowerCase(), checkout.toLowerCase());
  } finally {
    rmSync(aliasCheckout, { force: true });
  }
});

test("legacy two-host-rollout-host/1 lenovo receipt at marker path migrates A -> B, foreign rejected", () => {
  const { root, checkout, skills, sha1, advanceToV2 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  const foreignReceipt = JSON.stringify({
    schema: "two-host-rollout-host/1",
    host: "dell",
    checkout,
    head: sha1,
  });
  writeFileSync(marker, `${foreignReceipt}\n`);
  const rForeign = runApply(checkout, sha1, skills, join(root, "rf.json"));
  assert.equal(rForeign.status, 1);
  assert.equal(readFileSync(marker, "utf8"), `${foreignReceipt}\n`);

  const legacyLenovo = JSON.stringify({
    schema: "two-host-rollout-host/1",
    host: "lenovo",
    checkout,
    head: sha1,
  });
  writeFileSync(marker, `${legacyLenovo}\n`);
  const sha2 = advanceToV2();
  const rMig = runApply(checkout, sha2, skills, join(root, "rmig.json"));
  assert.equal(rMig.status, 0, rMig.stderr);
  const migrated = JSON.parse(readFileSync(marker, "utf8"));
  assert.equal(migrated.schema, "lenovo-worker-revision/1");
  assert.equal(migrated.head, sha2);
});

test("concurrent foreign marker created before exclusive create is preserved", () => {
  const { root, checkout, sha1 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  const foreignBytes = '{"schema":"foreign/1","keep":"concurrent"}\n';
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeCreate: (p) => writeFileSync(p, foreignBytes, "utf8"),
      }),
    (err) => err?.code === "EEXIST"
  );
  assert.equal(readFileSync(marker, "utf8"), foreignBytes);
});

test("foreign file swapped in after ownership check is preserved and refused", () => {
  const { root, checkout, sha1 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  pinLenovoRevisionMarker(checkout, sha1);
  const foreignBytes = '{"schema":"foreign/1","keep":"swapped-after-check"}\n';
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeReplace: (p) => writeFileSync(p, foreignBytes, "utf8"),
      }),
    /revision-marker-conflict/
  );
  assert.equal(readFileSync(marker, "utf8"), foreignBytes);

  // Concurrent foreign file arriving right before publish is also preserved without overwrite.
  rmSync(marker, { force: true });
  pinLenovoRevisionMarker(checkout, sha1);
  const concurrentBytes =
    '{"schema":"foreign/1","keep":"concurrent-publish"}\n';
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeCreate: (p) => writeFileSync(p, concurrentBytes, "utf8"),
      }),
    (err) => err?.code === "EEXIST"
  );
  assert.equal(readFileSync(marker, "utf8"), concurrentBytes);

  // Removing the foreign file and retrying recovers cleanly and clears .updating.
  rmSync(marker, { force: true });
  pinLenovoRevisionMarker(checkout, sha1);
  assert.equal(JSON.parse(readFileSync(marker, "utf8")).head, sha1);
  assert.throws(() => readFileSync(`${marker}.updating`, "utf8"), {
    code: "ENOENT",
  });
});

function runPyRevision(checkout) {
  return spawnSync(
    "python",
    [
      "-c",
      `import sys, pathlib; sys.path.insert(0, ${JSON.stringify(join(repoRoot, "scripts", "lenovo_worker"))}); import operator_config; print(operator_config.revision(pathlib.Path(${JSON.stringify(checkout)}))["head"])`,
    ],
    { encoding: "utf8" }
  );
}

test("interrupted .updating lock recovers with or without marker; foreign and live locks preserved", () => {
  const { root, checkout, sha1 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  const updating = `${marker}.updating`;
  pinLenovoRevisionMarker(checkout, sha1);

  // Foreign .updating file is refused and preserved.
  const foreignLock = '{"schema":"foreign/1"}\n';
  writeFileSync(updating, foreignLock, "utf8");
  assert.throws(
    () => pinLenovoRevisionMarker(checkout, sha1),
    /revision-marker-conflict/
  );
  assert.equal(readFileSync(updating, "utf8"), foreignLock);

  // Live .updating lock (current PID) is refused and preserved.
  const liveLock = `${JSON.stringify({
    schema: "lenovo-worker-revision-updating/1",
    pid: process.pid,
    checkout,
  })}\n`;
  writeFileSync(updating, liveLock, "utf8");
  assert.throws(
    () => pinLenovoRevisionMarker(checkout, sha1),
    /revision-marker-busy/
  );
  assert.equal(readFileSync(updating, "utf8"), liveLock);

  // Dead-PID .updating lock WITH existing marker recovers cleanly and operator_config.revision() succeeds.
  const deadLock = `${JSON.stringify({
    schema: "lenovo-worker-revision-updating/1",
    pid: 99999999,
    checkout,
  })}\n`;
  writeFileSync(updating, deadLock, "utf8");
  pinLenovoRevisionMarker(checkout, sha1);
  assert.throws(() => readFileSync(updating, "utf8"), { code: "ENOENT" });
  const pyCheck = runPyRevision(checkout);
  assert.equal(pyCheck.status, 0, pyCheck.stderr);
  assert.equal(pyCheck.stdout.trim(), sha1);

  // Dead-PID .updating lock WITHOUT marker also recovers cleanly.
  rmSync(marker, { force: true });
  writeFileSync(updating, deadLock, "utf8");
  pinLenovoRevisionMarker(checkout, sha1);
  assert.equal(JSON.parse(readFileSync(marker, "utf8")).head, sha1);
  assert.throws(() => readFileSync(updating, "utf8"), { code: "ENOENT" });

  // Concurrent recovery attempt while another owner replaces stale .updating is refused and preserves new owner's lock.
  writeFileSync(updating, deadLock, "utf8");
  const ownerBLock = `${JSON.stringify({
    schema: "lenovo-worker-revision-updating/1",
    pid: process.pid,
    token: "owner-b-token",
    checkout,
  })}\n`;
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeRecover: (p) => writeFileSync(p, ownerBLock, "utf8"),
      }),
    /revision-marker-busy/
  );
  assert.equal(readFileSync(updating, "utf8"), ownerBLock);
  assert.notEqual(runPyRevision(checkout).status, 0);
  rmSync(updating, { force: true });

  // Foreign directory at .updating.recover is refused and preserved (never recursively deleted).
  const recoverPath = `${updating}.recover`;
  mkdirSync(recoverPath, { recursive: true });
  const foreignNested = join(recoverPath, "keep.txt");
  writeFileSync(foreignNested, "foreign-dir-content\n", "utf8");
  writeFileSync(updating, deadLock, "utf8");
  assert.throws(
    () => pinLenovoRevisionMarker(checkout, sha1),
    /revision-marker-conflict/
  );
  assert.equal(readFileSync(foreignNested, "utf8"), "foreign-dir-content\n");
  rmSync(recoverPath, { recursive: true, force: true });

  // Crashed recovery leaving stale .updating.recover file (with dead PID) blocks operator_config.revision()
  // and recovers automatically on retry without manual cleanup.
  writeFileSync(
    recoverPath,
    `${JSON.stringify({
      schema: "lenovo-worker-revision-recover/1",
      pid: 99999999,
      token: "dead-recover-token",
      checkout,
    })}\n`,
    "utf8"
  );
  writeFileSync(updating, deadLock, "utf8");
  assert.notEqual(runPyRevision(checkout).status, 0);
  pinLenovoRevisionMarker(checkout, sha1);
  assert.throws(() => readFileSync(updating, "utf8"), { code: "ENOENT" });
  assert.throws(() => readFileSync(recoverPath, "utf8"), { code: "ENOENT" });
  const pyAfterRecover = runPyRevision(checkout);
  assert.equal(pyAfterRecover.status, 0, pyAfterRecover.stderr);
  assert.equal(pyAfterRecover.stdout.trim(), sha1);

  // Orphan stale .updating.recover (dead PID) WITHOUT .updating is also reclaimed on fast path.
  writeFileSync(
    recoverPath,
    `${JSON.stringify({
      schema: "lenovo-worker-revision-recover/1",
      pid: 99999999,
      token: "orphan-dead-recover",
      checkout,
    })}\n`,
    "utf8"
  );
  assert.notEqual(runPyRevision(checkout).status, 0);
  pinLenovoRevisionMarker(checkout, sha1);
  assert.throws(() => readFileSync(recoverPath, "utf8"), { code: "ENOENT" });
  assert.equal(runPyRevision(checkout).stdout.trim(), sha1);
});

test("concurrent origin/main drift during publication is refused", () => {
  const { root, checkout, sha1, advanceToV2 } = makeFixture();
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeCreate: () => {
          advanceToV2();
          git(checkout, ["fetch", "-q", "origin"]);
        },
      }),
    /revision-marker-stale/
  );
  assert.ok(
    readFileSync(join(root, "task-runner.worker-revision.json"), "utf8")
  );
});

test("directory swapped in before replacement is preserved at original path", () => {
  const { root, checkout, sha1 } = makeFixture();
  const marker = join(root, "task-runner.worker-revision.json");
  pinLenovoRevisionMarker(checkout, sha1);
  const sentinel = join(marker, "keep.txt");
  assert.throws(
    () =>
      pinLenovoRevisionMarker(checkout, sha1, {
        beforeReplace: (p) => {
          rmSync(p, { force: true });
          mkdirSync(p);
          writeFileSync(sentinel, "dir-data\n", "utf8");
        },
      }),
    /revision-marker-conflict/
  );
  assert.equal(readFileSync(sentinel, "utf8"), "dir-data\n");
});

test("dual rollout preserves previous marker when PAT fails", () => {
  const { root, checkout, skills, sha1, advanceToV2 } = makeFixture();
  const r1 = runApply(checkout, sha1, skills, join(root, "r1.json"));
  assert.equal(r1.status, 0, r1.stderr);
  const marker = join(root, "task-runner.worker-revision.json");
  const prevBytes = readFileSync(marker, "utf8");
  assert.equal(JSON.parse(prevBytes).head, sha1);

  const sha2 = advanceToV2();
  const patCheckout = join(root, "pat");
  const patSkills = join(root, "pat-skills");
  mkdirSync(patCheckout, { recursive: true });
  mkdirSync(patSkills, { recursive: true });
  const failStub = join(root, "pat-fail.mjs");
  writeFileSync(failStub, "process.exit(1);\n");
  const applyDual = join(
    repoRoot,
    "scripts",
    "two_host_rollout",
    "apply-dual-host.mjs"
  );
  const rd = spawnSync(
    process.execPath,
    [
      applyDual,
      "--checkout",
      checkout,
      "--target-sha",
      sha2,
      "--is-latest",
      "true",
      "--skills-dir",
      skills,
      "--pat-checkout",
      patCheckout,
      "--pat-sha",
      sha2,
      "--pat-skills-dir",
      patSkills,
      "--pat-rollout-script",
      failStub,
      "--receipt",
      join(root, "dual-fail.json"),
      "--host-label",
      "lenovo",
    ],
    { encoding: "utf8" }
  );
  assert.equal(rd.status, 1);
  const rdReceipt = JSON.parse(rd.stdout);
  assert.equal(rdReceipt.reason, "pat-install-failed");
  assert.equal(rdReceipt.taskRunner?.verdict, "updated");
  assert.equal(
    execFileSync("git", ["rev-parse", "HEAD"], {
      cwd: checkout,
      encoding: "utf8",
    }).trim(),
    sha2
  );
  assert.equal(readFileSync(marker, "utf8"), prevBytes);

  // Dual rollout with --receipt pointing at the marker must refuse (exit 2) before mutation.
  const rCollide = spawnSync(
    process.execPath,
    [
      applyDual,
      "--checkout",
      checkout,
      "--target-sha",
      sha2,
      "--is-latest",
      "true",
      "--skills-dir",
      skills,
      "--pat-checkout",
      patCheckout,
      "--pat-sha",
      sha2,
      "--pat-skills-dir",
      patSkills,
      "--pat-rollout-script",
      failStub,
      "--receipt",
      marker,
      "--host-label",
      "lenovo",
    ],
    { encoding: "utf8" }
  );
  assert.equal(rCollide.status, 2);
  assert.equal(readFileSync(marker, "utf8"), prevBytes);

  // Successful dual rollout automatically pins the revision marker to sha2.
  const okStub = join(root, "pat-ok.mjs");
  writeFileSync(
    okStub,
    `import { writeFileSync } from "node:fs";
const idx = process.argv.indexOf("--receipt");
const sha = process.argv[process.argv.indexOf("--pat-sha") + 1];
const dir = process.argv[process.argv.indexOf("--pat-checkout") + 1];
writeFileSync(process.argv[idx + 1], JSON.stringify({
  schema: "personal-agent-toolkit/skill-rollout@1",
  ok: true,
  mutation: "updated",
  installedCheckout: dir,
  pinnedRevision: sha,
  installedRevision: sha,
  targetRevision: sha,
  resolvedRevision: sha,
  headAfter: sha,
  cleanAfter: true,
  verification: {
    verified: true,
    verificationPasses: 1,
    checkoutClean: true,
    installedCheckoutHead: sha
  }
}));
`
  );
  const rOk = spawnSync(
    process.execPath,
    [
      applyDual,
      "--checkout",
      checkout,
      "--target-sha",
      sha2,
      "--is-latest",
      "true",
      "--skills-dir",
      skills,
      "--pat-checkout",
      patCheckout,
      "--pat-sha",
      sha2,
      "--pat-skills-dir",
      patSkills,
      "--pat-rollout-script",
      okStub,
      "--receipt",
      join(root, "dual-ok.json"),
      "--host-label",
      "lenovo",
    ],
    { encoding: "utf8" }
  );
  assert.equal(rOk.status, 0, rOk.stderr || rOk.stdout);
  assert.equal(JSON.parse(readFileSync(marker, "utf8")).head, sha2);
});
