import { test } from "node:test";
import { strict as assert } from "node:assert";
import { spawnSync } from "node:child_process";

test("batch file and single subtask fields are mutually exclusive before transport", () => {
  const result = spawnSync(
    process.execPath,
    [
      "scripts/t-jira.mjs",
      "create-subtask",
      "--op-id",
      "batch-test",
      "--parent",
      "LEL-1",
      "--file",
      "missing.json",
      "--summary",
      "x",
    ],
    { encoding: "utf8" }
  );
  assert.notEqual(result.status, 0);
  assert.match(result.stdout + result.stderr, /mutually exclusive/);
});
