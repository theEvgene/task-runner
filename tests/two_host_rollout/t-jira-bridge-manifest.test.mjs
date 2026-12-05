import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { collectTJiraSources } from "../../scripts/two_host_rollout/skills-assess.mjs";

test("the installed Jira runtime matches the rollout manifest", (t) => {
  const checkout = fileURLToPath(new URL("../../", import.meta.url));
  const target = mkdtempSync(join(tmpdir(), "t-jira-rollout-"));
  t.after(() => rmSync(target, { recursive: true, force: true }));

  execFileSync(
    process.execPath,
    [
      join(checkout, "scripts/install-cli-jira-skills.mjs"),
      "--target-root",
      target,
      "--no-retire-legacy",
    ],
    { cwd: checkout }
  );
  const paths = execFileSync("git", ["ls-files", "-z"], {
    cwd: checkout,
    encoding: "utf8",
  }).split("\0");
  const manifest = JSON.parse(
    readFileSync(join(target, "t-jira/runtime-manifest.json"), "utf8")
  );

  assert.ok(manifest.files["scripts/t_jira/bridge_runner.py"]);
  assert.deepEqual(
    Object.keys(manifest.files).sort(),
    Object.keys(collectTJiraSources(paths)).sort()
  );
});
