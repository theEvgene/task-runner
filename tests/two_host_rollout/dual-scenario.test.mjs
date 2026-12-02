import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(here, "..", "..");
const requestDual = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "request-dual-rollout.mjs"
);
const verifyDual = join(
  repoRoot,
  "scripts",
  "two_host_rollout",
  "verify-dual-readback.mjs"
);
const TRT = "a".repeat(40);
const PAT = "b".repeat(40);

function cli(script, args) {
  try {
    return {
      code: 0,
      out: execFileSync("node", [script, ...args], { encoding: "utf8" }),
    };
  } catch (error) {
    return {
      code: error.status ?? 1,
      out: `${error.stdout ?? ""}${error.stderr ?? ""}`,
    };
  }
}

function dualDoc(verdict = "updated", reason = "updated") {
  return {
    schema: "two-host-dual-host/1",
    verdict,
    reason,
    taskRunnerTarget: TRT,
    patTarget: PAT,
    isLatest: true,
    checkout: "C:\\tr",
    patCheckout: "C:\\pat",
    taskRunner: {
      schema: "two-host-rollout-host/1",
      verdict: "updated",
      reason: "updated",
      targetSha: TRT,
      isLatest: true,
      branch: "main",
      head: TRT,
      originMain: TRT,
      clean: true,
      skills: { state: "current" },
    },
    pat: {
      schema: "personal-agent-toolkit/skill-rollout@1",
      ok: true,
      pinnedRevision: PAT,
      installedRevision: PAT,
      installedCheckout: "C:\\pat",
      verification: {
        installedCheckoutHead: PAT,
        verified: true,
        verificationPasses: 1,
        checkoutClean: true,
        junctions: { mismatched: [] },
        verificationErrors: [],
        installProblems: [],
      },
    },
  };
}

function baseArgs(root, shared, commandFile) {
  return [
    "--node",
    "C:\\lenovo\\node.exe",
    "--lenovo-checkout",
    "C:\\lenovo\\task-runner",
    "--lenovo-skills-dir",
    "C:\\lenovo\\skills",
    "--lenovo-pat-checkout",
    "C:\\lenovo\\pat",
    "--lenovo-pat-skills-dir",
    "C:\\lenovo\\pat-skills",
    "--task-runner-sha",
    TRT,
    "--pat-sha",
    PAT,
    "--is-latest",
    "true",
    "--request-name",
    "dual.json",
    "--command-file",
    commandFile,
    "--shared",
    shared,
  ];
}

test("request builder pins two SHAs in one secret-free Lenovo job", () => {
  const root = mkdtempSync(join(tmpdir(), "dual-req-"));
  const shared = join(root, "share");
  mkdirSync(shared, { recursive: true });
  const commandFile = join(root, "cmd.txt");
  const r = cli(requestDual, baseArgs(root, shared, commandFile));
  assert.equal(r.code, 0, r.out);
  const built = JSON.parse(r.out);
  assert.equal(built.requestSha256.length, 64);
  const stored = JSON.parse(readFileSync(join(shared, "dual.json"), "utf8"));
  assert.equal(stored.schema, "two-host-dual-rollout-request/1");
  assert.equal(stored.taskRunnerSha, TRT);
  assert.equal(stored.patSha, PAT);
  const command = readFileSync(commandFile, "utf8");
  assert.match(command, /apply-dual-host\.mjs/);
  assert.match(command, /'--host-label' 'lenovo'/);
  assert.match(command, new RegExp(TRT));
  assert.match(command, new RegExp(PAT));
  assert.doesNotMatch(command, /JIRA_SESSION_COOKIE|DCO_.*TOKEN/);
});

test("request builder refuses a bad second pin", () => {
  const root = mkdtempSync(join(tmpdir(), "dual-req-"));
  mkdirSync(join(root, "share"), { recursive: true });
  const bad = cli(
    requestDual,
    baseArgs(root, join(root, "share"), join(root, "cmd.txt")).map((v, i, a) =>
      a[i - 1] === "--pat-sha" ? "zzz" : v
    )
  );
  assert.notEqual(bad.code, 0);
});

test("verify accepts four verified combos and rerun is identical", () => {
  const root = mkdtempSync(join(tmpdir(), "dual-verify-"));
  const dell = join(root, "dell.json");
  const lenovo = join(root, "lenovo.json");
  writeFileSync(dell, JSON.stringify(dualDoc()));
  writeFileSync(lenovo, JSON.stringify(dualDoc()));
  const args = [
    "--dell-receipt",
    dell,
    "--lenovo-receipt",
    lenovo,
    "--task-runner-sha",
    TRT,
    "--pat-sha",
    PAT,
    "--is-latest",
    "true",
  ];
  const first = cli(verifyDual, args);
  const second = cli(verifyDual, args);
  assert.equal(first.code, 0, first.out);
  assert.equal(second.code, 0, second.out);
  assert.equal(JSON.parse(first.out).verdict, "updated");
  assert.equal(
    first.out,
    second.out,
    "idempotent rerun: same pins give the same receipt"
  );
});

test("verify reports partial on one refused host and mismatch on drift", () => {
  const root = mkdtempSync(join(tmpdir(), "dual-verify-"));
  const dell = join(root, "dell.json");
  const lenovo = join(root, "lenovo.json");
  writeFileSync(dell, JSON.stringify(dualDoc("refused", "dirty-checkout")));
  writeFileSync(lenovo, JSON.stringify(dualDoc()));
  const partial = cli(verifyDual, [
    "--dell-receipt",
    dell,
    "--lenovo-receipt",
    lenovo,
    "--task-runner-sha",
    TRT,
    "--pat-sha",
    PAT,
    "--is-latest",
    "true",
  ]);
  assert.notEqual(partial.code, 0);
  assert.equal(JSON.parse(partial.out).verdict, "partial");
  // Drifted PAT pin on one host is never updated.
  writeFileSync(dell, JSON.stringify(dualDoc()));
  const drift = cli(verifyDual, [
    "--dell-receipt",
    dell,
    "--lenovo-receipt",
    lenovo,
    "--task-runner-sha",
    TRT,
    "--pat-sha",
    "c".repeat(40),
    "--is-latest",
    "true",
  ]);
  assert.notEqual(drift.code, 0);
  assert.notEqual(JSON.parse(drift.out).verdict, "updated");
});

test("apply-dual-host propagates host role to apply-host for dell vs lenovo", () => {
  const root = mkdtempSync(join(tmpdir(), "dual-host-role-"));
  const remote = join(root, "origin.git");
  execFileSync(
    "git",
    ["init", "--bare", "--initial-branch=main", "-q", remote],
    { cwd: root }
  );
  const trCheckout = join(root, "tr");
  execFileSync("git", ["clone", "-q", remote, trCheckout], { cwd: root });
  execFileSync("git", ["checkout", "-q", "-b", "main"], { cwd: trCheckout });
  for (const [rel, content] of [
    [
      "skills/t-jira/SKILL.md",
      readFileSync(join(repoRoot, "skills/t-jira/SKILL.md")),
    ],
    [
      "skills/t-jira/scripts/resolve.ps1",
      readFileSync(join(repoRoot, "skills/t-jira/scripts/resolve.ps1")),
    ],
    ["scripts/t-jira.mjs", "console.log('ok');\n"],
    ["scripts/jira_protocol/protocol.mjs", "export {};\n"],
  ]) {
    mkdirSync(dirname(join(trCheckout, rel)), { recursive: true });
    writeFileSync(join(trCheckout, rel), content);
  }
  execFileSync("git", ["add", "-A"], { cwd: trCheckout });
  execFileSync(
    "git",
    [
      "-c",
      "user.name=t",
      "-c",
      "user.email=t@t",
      "commit",
      "-q",
      "-m",
      "t-jira",
    ],
    { cwd: trCheckout }
  );
  execFileSync("git", ["push", "-q", "origin", "main"], { cwd: trCheckout });
  const trSha = execFileSync("git", ["rev-parse", "HEAD"], {
    cwd: trCheckout,
    encoding: "utf8",
  }).trim();

  const patCheckout = join(root, "pat");
  mkdirSync(patCheckout, { recursive: true });
  const patStub = join(root, "pat-stub.mjs");
  writeFileSync(
    patStub,
    `import { writeFileSync } from "node:fs";
const args = process.argv.slice(2);
const out = {};
for (let i = 0; i < args.length; i += 2) out[args[i]] = args[i + 1];
writeFileSync(out["--receipt"], JSON.stringify({
  schema: "personal-agent-toolkit/skill-rollout@1",
  ok: true,
  pinnedRevision: out["--pat-sha"],
  installedRevision: out["--pat-sha"],
  installedCheckout: out["--pat-checkout"],
  mutation: "none",
  verification: {
    installedCheckoutHead: out["--pat-sha"],
    verified: true,
    verificationPasses: 1,
    checkoutClean: true,
    junctions: { mismatched: [] },
    verificationErrors: [],
    installProblems: [],
  },
}));
`
  );

  const applyDual = join(
    repoRoot,
    "scripts",
    "two_host_rollout",
    "apply-dual-host.mjs"
  );
  const dellSkills = join(root, "dell-skills");
  const dellReceipt = join(root, "dell-dual.json");
  const dell = cli(applyDual, [
    "--checkout",
    trCheckout,
    "--target-sha",
    trSha,
    "--is-latest",
    "true",
    "--skills-dir",
    dellSkills,
    "--pat-checkout",
    patCheckout,
    "--pat-sha",
    PAT,
    "--pat-skills-dir",
    join(root, "pat-skills"),
    "--pat-rollout-script",
    patStub,
    "--receipt",
    dellReceipt,
    "--host-label",
    "dell",
  ]);
  assert.equal(dell.code, 0, dell.out);
  const dellJson = JSON.parse(dell.out);
  assert.equal(dellJson.host, "dell");
  assert.equal(dellJson.taskRunner.host, "dell");
  assert.equal(dellJson.taskRunner.skills.model, "none");
  assert.deepEqual(dellJson.taskRunner.skills.files, []);

  const lenovoSkills = join(root, "lenovo-skills");
  const lenovoReceipt = join(root, "lenovo-dual.json");
  const lenovo = cli(applyDual, [
    "--checkout",
    trCheckout,
    "--target-sha",
    trSha,
    "--is-latest",
    "true",
    "--skills-dir",
    lenovoSkills,
    "--pat-checkout",
    patCheckout,
    "--pat-sha",
    PAT,
    "--pat-skills-dir",
    join(root, "pat-skills"),
    "--pat-rollout-script",
    patStub,
    "--receipt",
    lenovoReceipt,
    "--host-label",
    "lenovo",
  ]);
  assert.equal(lenovo.code, 0, lenovo.out);
  const lenovoJson = JSON.parse(lenovo.out);
  assert.equal(lenovoJson.host, "lenovo");
  assert.equal(lenovoJson.taskRunner.host, "lenovo");
  assert.equal(lenovoJson.taskRunner.skills.model, "copy");
  assert.deepEqual(lenovoJson.taskRunner.skills.files, ["t-jira"]);
});
