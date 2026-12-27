import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fetchBridgeJob, runBridgeJob } from "../../scripts/t_jira/bridge-client.mjs";

import {
  BridgeRouteError,
  issueLink,
  loadBridgeConfig,
} from "../../scripts/t_jira/bridge-config.mjs";
import {
  buildBridgeRequest,
  deriveJobId,
  requestDigest,
} from "../../scripts/t_jira/bridge-argv.mjs";

function tempDir(t) {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-bridge-cfg-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function writeConfig(dir, overrides = {}) {
  const path = join(dir, "lan-bridge.json");
  writeFileSync(
    path,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: join(dir, "queue"),
      key_file: join(dir, "key.bin"),
      key_format: "raw",
      dell_python: process.execPath,
      lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
      jira_instance: "jira3.tcsbank.ru",
      wait_seconds: 5,
      poll_seconds: 0.1,
      ...overrides,
    })
  );
  return path;
}

test("config loads owner-provided paths and normalizes the Jira instance", (t) => {
  const dir = tempDir(t);
  const path = writeConfig(dir, { jira_instance: "https://jira3.example/" });
  const env = { T_JIRA_BRIDGE_CONFIG: path };
  const cfg = loadBridgeConfig({ env });
  assert.equal(cfg.queue_dir, join(dir, "queue"));
  assert.equal(cfg.key_format, "raw");
  assert.equal(cfg.jira_instance, "jira3.example");
  assert.equal(cfg.wait_seconds, 5);
  assert.equal(cfg.job_timeout_seconds, 300);
});

test("missing or non-absolute settings fail closed with named fields", (t) => {
  const dir = tempDir(t);
  const path = writeConfig(dir, {
    lenovo_jira_working_dir: "",
    jira_instance: "",
  });
  assert.throws(
    () => loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: path } }),
    (error) =>
      error instanceof BridgeRouteError &&
      error.code === "bridge_config_missing" &&
      error.details.missing.includes("lenovo_jira_working_dir") &&
      error.details.missing.includes("jira_instance")
  );

  const relative = writeConfig(dir, { queue_dir: "relative/queue" });
  assert.throws(
    () => loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: relative } }),
    (error) => error.code === "bridge_config_invalid"
  );
});

test("canonical issue links use the configured bare Jira host", () => {
  assert.equal(
    issueLink("jira3.tcsbank.ru", "LEL-1"),
    "https://jira3.tcsbank.ru/browse/LEL-1"
  );
  assert.equal(issueLink("", "LEL-1"), null);
});

test("a named Jira instance resolves to its canonical host, never a bare alias", (t) => {
  assert.equal(
    issueLink("jira3", "LEL-9"),
    "https://jira3.tcsbank.ru/browse/LEL-9"
  );
  assert.equal(issueLink("jira-unknown", "LEL-9"), null);

  const dir = tempDir(t);
  const named = writeConfig(dir, { jira_instance: "jira3" });
  const cfg = loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: named } });
  assert.equal(cfg.jira_instance, "jira3");
  assert.equal(
    issueLink(cfg.jira_instance, "LEL-9"),
    "https://jira3.tcsbank.ru/browse/LEL-9"
  );

  const unknown = writeConfig(dir, { jira_instance: "jira-unknown" });
  assert.throws(
    () => loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: unknown } }),
    (error) =>
      error instanceof BridgeRouteError &&
      error.code === "bridge_config_invalid" &&
      error.details.field === "jira_instance"
  );
});

test("digest and job id are stable for the same original operation", () => {
  const first = requestDigest("confirm", { "op-id": "op1", digest: "d1" });
  const second = requestDigest("confirm", { digest: "d1", "op-id": "op1" });
  assert.equal(first, second);
  assert.equal(
    deriveJobId("op1", "confirm", first),
    deriveJobId("op1", "confirm", second)
  );
  assert.match(deriveJobId("op1", "confirm", first), /^[0-9a-f]{32}$/);
});

test("unsafe values travel as base64 env parts and staged files rewrite to Lenovo", (t) => {
  const dir = tempDir(t);
  const cfg = {
    lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
    shared_dell_dir: dir,
    shared_lenovo_dir: "\\\\lenovo\\share",
    dell_python: process.execPath,
  };
  const request = buildBridgeRequest({
    command: "search",
    args: ["--instance", "jira3", "--project", "LEL", "--terms", '["a"]'],
    cfg,
    opId: null,
  });
  assert.equal(
    request.parts[0],
    "C:\\lenovo\\skills\\t-jira\\scripts\\resolve.ps1"
  );
  const encoded = request.parts.find((part) => typeof part === "object");
  assert.ok(encoded, "quoted JSON must be carried through an env reference");
  assert.equal(request.env[encoded.env], '["a"]');
  assert.ok(request.env.T_JIRA_CHUNK_DIR.endsWith("\\t-jira-chunks"));

  const input = join(dir, "subtasks.json");
  writeFileSync(input, JSON.stringify([{ summary: "Child" }]));
  const staged = [];
  const write = buildBridgeRequest({
    command: "create-subtask",
    args: ["--op-id", "op1", "--parent", "LEL-1", "--file", input],
    cfg,
    opId: "op1",
    stagedOut: staged,
  });
  assert.equal(staged.length, 1);
  const remote = write.parts.find((part) =>
    String(part).includes("t-jira-staging")
  );
  assert.match(remote, /^\\\\lenovo\\share\\t-jira-staging\\/);

  const description = join(dir, "description.md");
  writeFileSync(description, "Replacement body");
  const editStaged = [];
  const edit = buildBridgeRequest({
    command: "edit",
    args: [
      "--op-id",
      "op2",
      "--issue",
      "LEL-1",
      "--expected-hash",
      "a".repeat(64),
      "--description-file",
      description,
    ],
    cfg,
    opId: "op2",
    stagedOut: editStaged,
  });
  assert.equal(editStaged.length, 1);
  assert.match(
    edit.parts.find((part) => String(part).includes("t-jira-staging")),
    /^\\\\lenovo\\share\\t-jira-staging\\/
  );

  assert.throws(
    () =>
      buildBridgeRequest({
        command: "create-subtask",
        args: ["--op-id", "op1", "--parent", "LEL-1", "--file", input],
        cfg: { ...cfg, shared_dell_dir: "", shared_lenovo_dir: "" },
        opId: "op1",
      }),
    (error) => error.code === "input_staging_required"
  );
});

test("oversized rendered commands refuse before publishing", (t) => {
  const dir = tempDir(t);
  const cfg = {
    lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
    shared_dell_dir: dir,
    shared_lenovo_dir: "\\\\lenovo\\share",
  };
  assert.throws(
    () =>
      buildBridgeRequest({
        command: "create-backlog-issue",
        args: ["--op-id", "op1", "--summary", "s".repeat(30000)],
        cfg,
        opId: "op1",
      }),
    (error) => error.code === "bridge_command_too_large"
  );
});

test("poll_seconds defaults to adaptive polling and respects raw and env overrides", (t) => {
  const dir = tempDir(t);
  const path = writeConfig(dir, { poll_seconds: undefined });
  const cfgDefault = loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: path } });
  assert.equal(cfgDefault.poll_seconds, undefined);

  for (const interval of [undefined, 2, 30]) {
    const file = writeConfig(dir, { poll_seconds: interval });
    const cfg = loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: file } });
    for (const send of [runBridgeJob, fetchBridgeJob]) {
      const spawn = (_, __, { input }) => ({ status: 0, stdout: input });
      const { body } = send({ cfg, spawn });
      assert.equal(Object.hasOwn(body, "poll_seconds"), interval !== undefined);
      assert.equal(body.poll_seconds, interval);
    }
  }

  const rawPath = writeConfig(dir, { poll_seconds: 5 });
  const cfgRaw = loadBridgeConfig({ env: { T_JIRA_BRIDGE_CONFIG: rawPath } });
  assert.equal(cfgRaw.poll_seconds, 5);

  const cfgEnv = loadBridgeConfig({
    env: { T_JIRA_BRIDGE_CONFIG: rawPath, T_JIRA_BRIDGE_POLL: "0.5" },
  });
  assert.equal(cfgEnv.poll_seconds, 0.5);
});
