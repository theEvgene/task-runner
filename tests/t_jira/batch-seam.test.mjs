import { test } from "node:test";
import { strict as assert } from "node:assert";
import { spawnSync } from "node:child_process";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const cli = "scripts/t-jira.mjs";
function makeEnv(dir, extra) {
  return { ...process.env, T_JIRA_STATE_DIR: join(dir, "state"),
    T_JIRA_CHUNK_DIR: join(dir, "chunks"), T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"), ...extra };
}

function runCliAsync(args, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...args], { env });
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", reject);
    child.on("close", (status) => {
      let json = null;
      try {
        json = JSON.parse(stdout);
      } catch {}
      resolve({ status, stdout, stderr, json });
    });
  });
}

test("transition planning 401 reports no mutation and makes no writes", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-401-"));
  const methods = [];
  const server = createServer((req, res) => {
    methods.push(req.method);
    res.writeHead(401, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "unauthorized" }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  });
  const env = makeEnv(dir, { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: `http://127.0.0.1:${server.address().port}`, JIRA_TEST_TOKEN: "fixture-token" });
  for (const args of [
    ["transition", "--op-id", "one", "--issue", "LEL-1", "--transition-id", "1", "--target-column", "2"],
    ["transition-to-status", "--op-id", "two", "--issue", "LEL-1", "--status", "2"],
  ]) {
    const result = await runCliAsync(args, env);
    assert.equal(result.status, 1);
    assert.equal(result.json.error.httpStatus, 401);
    assert.equal(result.json.error.phase, "planning");
    assert.equal(result.json.error.mutation, "not_attempted");
  }
  assert.ok(methods.length > 0);
  assert.ok(methods.every((method) => method === "GET"));
});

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
