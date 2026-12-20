import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { collectTJiraSources } from "../../scripts/two_host_rollout/skills-assess.mjs";

const checkout = fileURLToPath(new URL("../../", import.meta.url));

function installedPaths(runtime, target) {
  execFileSync(
    process.execPath,
    [
      join(checkout, "scripts/install-cli-jira-skills.mjs"),
      "--target-root",
      target,
      "--runtime-root",
      runtime,
      "--no-retire-legacy",
    ],
    { cwd: checkout }
  );
  const manifest = JSON.parse(
    readFileSync(join(target, "t-jira/runtime-manifest.json"), "utf8")
  );
  return Object.keys(manifest.files).sort();
}

test("the installed Jira runtime matches the rollout manifest", (t) => {
  const target = mkdtempSync(join(tmpdir(), "t-jira-rollout-"));
  t.after(() => rmSync(target, { recursive: true, force: true }));
  const paths = execFileSync("git", ["ls-files", "-z"], {
    cwd: checkout,
    encoding: "utf8",
  }).split("\0");

  const installed = installedPaths(checkout, target);
  assert.ok(installed.includes("scripts/t_jira/bridge_runner.py"));
  assert.ok(installed.includes("scripts/t-jira-session.mjs"));
  assert.deepEqual(installed, Object.keys(collectTJiraSources(paths)).sort());
});

test("a runtime without the signed queue leaves out optional helpers", (t) => {
  const root = mkdtempSync(join(tmpdir(), "t-jira-local-rollout-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const runtime = join(root, "runtime");
  const target = join(root, "installed");
  const paths = [
    "skills/t-jira/SKILL.md",
    "skills/t-jira/scripts/resolve.ps1",
    "scripts/t-jira.mjs",
    "scripts/t-jira-session.mjs",
    "scripts/jira_protocol/protocol.mjs",
    "scripts/dell_lan/shell_command.py",
  ];
  for (const path of paths) {
    const file = join(runtime, path);
    mkdirSync(dirname(file), { recursive: true });
    copyFileSync(join(checkout, path), file);
  }

  const installed = installedPaths(runtime, target);
  assert.ok(!installed.includes("scripts/dell_lan/shell_command.py"));
  assert.deepEqual(installed, Object.keys(collectTJiraSources(paths)).sort());
});

test("the durable session module is packaged with the Jira runtime", () => {
  const sources = collectTJiraSources([
    "skills/t-jira/SKILL.md",
    "scripts/t-jira.mjs",
    "scripts/t-jira-auth-local.mjs",
    "scripts/t-jira-auth-file.mjs",
    "scripts/t-jira-diagnostics.mjs",
    "scripts/t-jira-probes.mjs",
    "scripts/unrelated.py",
  ]);
  assert.ok(sources["scripts/t-jira-auth-local.mjs"]);
  assert.ok(sources["scripts/t-jira-auth-file.mjs"]);
  assert.ok(sources["scripts/t-jira-diagnostics.mjs"]);
  assert.ok(sources["scripts/t-jira-probes.mjs"]);
  assert.equal(sources["scripts/unrelated.py"], undefined);
});
