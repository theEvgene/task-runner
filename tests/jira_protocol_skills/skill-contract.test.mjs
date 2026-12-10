import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { spawnSync } from "node:child_process";
import {
  lstat,
  mkdir,
  mkdtemp,
  readdir,
  readFile,
  rm,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = new URL("../../", import.meta.url);
const rootPath = fileURLToPath(root);
const installer = join(rootPath, "scripts", "install-cli-jira-skills.mjs");
const launcher = join(rootPath, "scripts", "t-jira.mjs");

const retiredNames = [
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

const expectedCommands = [
  "auth-login",
  "auth-check",
  "auth-close",
  "extract",
  "siblings",
  "read-chunk",
  "comment",
  "create-backlog-issue",
  "create-subtask",
  "transition-to-status",
  "transition",
  "assign",
  "flag",
  "confirm",
  "resume",
  "status",
  "validate",
  "read-fields",
  "search",
];

test("retired cli-* skill dirs are removed and sole t-jira skill binds discovery and docs", async () => {
  for (const name of retiredNames) {
    await assert.rejects(
      lstat(join(rootPath, "skills", name)),
      /ENOENT/,
      `${name} must be retired`
    );
  }
  const skillText = await readFile(
    join(rootPath, "skills", "t-jira", "SKILL.md"),
    "utf8"
  );
  assert.match(skillText, /^\uFEFF?---\r?\nname: t-jira\r?\n/);
  assert.match(skillText, /status.*resume/);
  assert.match(skillText, /scripts\\resolve\.ps1/);
  assert.match(skillText, /--help --json/);

  const resolveText = await readFile(
    join(rootPath, "skills", "t-jira", "scripts", "resolve.ps1"),
    "utf8"
  );
  assert.match(resolveText, /scripts\\t-jira\.mjs/);

  const docText = await readFile(join(rootPath, "docs", "t-jira.md"), "utf8");
  assert.match(docText, /scripts\/t-jira\.mjs/);
  assert.match(docText, /--help --json/);
  assert.match(docText, /status/);
  assert.match(docText, /resume/);
});

test("launcher no-arg invocation emits structured help guidance and --help --json lists commands", async (t) => {
  const temporary = await mkdtemp(join(tmpdir(), "t-jira-launcher-"));
  t.after(() => rm(temporary, { recursive: true, force: true }));
  const env = {
    ...process.env,
    T_JIRA_LOG_FILE: join(temporary, "t-jira.jsonl"),
  };

  const noArg = spawnSync(process.execPath, [launcher], {
    cwd: rootPath,
    encoding: "utf8",
    env,
  });
  assert.equal(noArg.status, 2);
  const noArgPayload = JSON.parse(noArg.stdout);
  assert.equal(noArgPayload.ok, false);
  assert.equal(noArgPayload.error.code, "INVALID_REQUEST");
  assert.equal(noArgPayload.error.message, "Command required");
  assert.deepEqual(noArgPayload.next_actions, [
    { kind: "help", argv: ["--help", "--json"] },
  ]);

  const jsonHelp = spawnSync(process.execPath, [launcher, "--help", "--json"], {
    cwd: rootPath,
    encoding: "utf8",
    env,
  });
  assert.equal(jsonHelp.status, 0, jsonHelp.stderr || jsonHelp.stdout);
  const helpPayload = JSON.parse(jsonHelp.stdout);
  assert.equal(helpPayload.usage, "t-jira <command> [options] [--json]");
  for (const cmd of expectedCommands) {
    assert.ok(
      Object.hasOwn(helpPayload.commands, cmd),
      `missing command in help: ${cmd}`
    );
  }

  const scopedHelp = spawnSync(
    process.execPath,
    [launcher, "transition", "--help", "--json"],
    { cwd: rootPath, encoding: "utf8", env }
  );
  assert.equal(scopedHelp.status, 0, scopedHelp.stderr || scopedHelp.stdout);
  const scopedPayload = JSON.parse(scopedHelp.stdout);
  assert.deepEqual(Object.keys(scopedPayload.commands), ["transition"]);
});

test("installer source packages sole t-jira with sha256 t-jira-install/1 manifest", async () => {
  const text = await readFile(installer, "utf8");
  assert.match(text, /skills\/t-jira\/SKILL\.md/);
  assert.match(text, /skills\/t-jira\/scripts\/resolve\.ps1/);
  assert.match(text, /scripts\/t-jira\.mjs/);
  assert.match(text, /scripts\/jira_protocol/);
  assert.match(text, /sha256/);
  assert.match(text, /t-jira-install\/1/);
  for (const name of retiredNames) {
    assert.doesNotMatch(
      text,
      new RegExp(name),
      `installer must not package retired ${name}`
    );
  }
});

test("installer copies sole t-jira runtime, verifies hashes, leaves runnable entry, and supports unchanged reinstall", async (t) => {
  const temporary = await mkdtemp(join(tmpdir(), "t-jira-install-"));
  const target = join(temporary, "skills");
  t.after(() => rm(temporary, { recursive: true, force: true }));
  const env = {
    ...process.env,
    T_JIRA_LOG_FILE: join(temporary, "t-jira.jsonl"),
  };

  const install = spawnSync(
    process.execPath,
    [installer, "--target-root", target],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.equal(install.status, 0, install.stderr || install.stdout);
  const installed = join(target, "t-jira");
  assert.deepEqual(JSON.parse(install.stdout), { installed: [installed] });
  assert.deepEqual(await readdir(target), ["t-jira"]);

  const manifestText = await readFile(
    join(installed, "runtime-manifest.json"),
    "utf8"
  );
  const manifest = JSON.parse(manifestText);
  assert.equal(manifest.schema, "t-jira-install/1");
  assert.ok(manifest.files["SKILL.md"]);
  assert.ok(manifest.files["scripts/resolve.ps1"]);
  assert.ok(manifest.files["scripts/t-jira.mjs"]);
  assert.ok(manifest.files["scripts/t-jira-session.mjs"]);
  for (const [relative, expected] of Object.entries(manifest.files)) {
    const actual = createHash("sha256")
      .update(await readFile(join(installed, relative)))
      .digest("hex");
    assert.equal(actual, expected, `t-jira/${relative}`);
  }

  const installedCli = join(installed, "scripts", "t-jira.mjs");
  const noArg = spawnSync(process.execPath, [installedCli], {
    cwd: temporary,
    encoding: "utf8",
    env,
  });
  assert.equal(noArg.status, 2);
  assert.equal(JSON.parse(noArg.stdout).error.code, "INVALID_REQUEST");
  assert.doesNotMatch(`${noArg.stdout}${noArg.stderr}`, /ERR_MODULE_NOT_FOUND/);

  if (process.platform === "win32") {
    const launch = spawnSync(
      "powershell.exe",
      ["-NoProfile", "-File", join(installed, "scripts", "resolve.ps1")],
      {
        cwd: temporary,
        encoding: "utf8",
        env: { ...env, T_JIRA_NODE: process.execPath },
      }
    );
    assert.equal(launch.status, 2, launch.error?.message ?? launch.stderr);
    assert.deepEqual(JSON.parse(launch.stdout), JSON.parse(noArg.stdout));
  }

  const helpRun = spawnSync(
    process.execPath,
    [installedCli, "--help", "--json"],
    {
      cwd: temporary,
      encoding: "utf8",
      env,
    }
  );
  assert.equal(helpRun.status, 0, helpRun.stderr || helpRun.stdout);
  assert.ok(JSON.parse(helpRun.stdout).commands.extract);

  const reinstall = spawnSync(
    process.execPath,
    [installer, "--target-root", target],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.equal(reinstall.status, 0, reinstall.stderr || reinstall.stdout);
  assert.deepEqual(JSON.parse(reinstall.stdout), {
    installed: [],
    unchanged: [installed],
  });
  assert.equal(
    await readFile(join(installed, "runtime-manifest.json"), "utf8"),
    manifestText
  );
  assert.deepEqual(await readdir(target), ["t-jira"]);
});

test("installer preserves foreign destinations and tampered installs without staging leftovers", async (t) => {
  const temporary = await mkdtemp(join(tmpdir(), "t-jira-foreign-"));
  t.after(() => rm(temporary, { recursive: true, force: true }));

  const foreignTarget = join(temporary, "foreign-dir");
  const foreignDest = join(foreignTarget, "t-jira");
  await mkdir(foreignDest, { recursive: true });
  await writeFile(join(foreignDest, "foreign.txt"), "keep-me\n", "utf8");

  const refuseDir = spawnSync(
    process.execPath,
    [installer, "--target-root", foreignTarget],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.notEqual(refuseDir.status, 0);
  assert.match(refuseDir.stderr, /refusing unknown destination/);
  assert.equal(
    await readFile(join(foreignDest, "foreign.txt"), "utf8"),
    "keep-me\n"
  );
  await assert.rejects(
    readFile(join(foreignDest, "runtime-manifest.json")),
    /ENOENT/
  );
  assert.deepEqual(await readdir(foreignTarget), ["t-jira"]);
  const previewConflict = spawnSync(
    process.execPath,
    [installer, "--target-root", foreignTarget, "--preview"],
    {
      cwd: temporary,
      encoding: "utf8",
    }
  );
  assert.equal(previewConflict.status, 1);
  assert.equal(JSON.parse(previewConflict.stdout).tJira.action, "conflict");

  const fileTarget = join(temporary, "foreign-file");
  await mkdir(fileTarget, { recursive: true });
  await writeFile(join(fileTarget, "t-jira"), "not-a-dir\n", "utf8");
  const refuseFile = spawnSync(
    process.execPath,
    [installer, "--target-root", fileTarget],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.notEqual(refuseFile.status, 0);
  assert.match(refuseFile.stderr, /refusing unknown destination/);
  assert.equal(
    await readFile(join(fileTarget, "t-jira"), "utf8"),
    "not-a-dir\n"
  );
  assert.deepEqual(await readdir(fileTarget), ["t-jira"]);

  const tamperedTarget = join(temporary, "tampered");
  const initial = spawnSync(
    process.execPath,
    [installer, "--target-root", tamperedTarget],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.equal(initial.status, 0, initial.stderr || initial.stdout);
  const installedCli = join(tamperedTarget, "t-jira", "scripts", "t-jira.mjs");
  await writeFile(installedCli, "tampered\n", "utf8");
  const refuseTampered = spawnSync(
    process.execPath,
    [installer, "--target-root", tamperedTarget],
    {
      cwd: rootPath,
      encoding: "utf8",
    }
  );
  assert.notEqual(refuseTampered.status, 0);
  assert.match(
    refuseTampered.stderr,
    /refusing unknown destination.*changed file/
  );
  assert.equal(await readFile(installedCli, "utf8"), "tampered\n");
  assert.deepEqual(await readdir(tamperedTarget), ["t-jira"]);

  const missingRuntimeTarget = join(temporary, "missing-runtime-target");
  const badRuntime = join(temporary, "bad-runtime");
  await mkdir(join(badRuntime, "scripts", "jira_protocol"), {
    recursive: true,
  });
  const refuseBadRuntime = spawnSync(
    process.execPath,
    [
      installer,
      "--target-root",
      missingRuntimeTarget,
      "--runtime-root",
      badRuntime,
    ],
    { cwd: rootPath, encoding: "utf8" }
  );
  assert.notEqual(refuseBadRuntime.status, 0);
  assert.match(refuseBadRuntime.stderr, /missing scripts\/t-jira\.mjs/);
  await assert.rejects(lstat(join(missingRuntimeTarget, "t-jira")), /ENOENT/);
});

const PYTHON =
  process.env.T_JIRA_TEST_PYTHON ??
  "C:\\Users\\rb199787\\AppData\\Local\\Programs\\Python\\Python313\\python.exe";

const BRIDGE_RUNTIME_FILES = [
  "scripts/t-jira-session.mjs",
  "scripts/t_jira/bridge-argv.mjs",
  "scripts/t_jira/bridge-client.mjs",
  "scripts/t_jira/bridge-config.mjs",
  "scripts/t_jira/bridge-route.mjs",
  "scripts/t_jira/bridge-state.mjs",
  "scripts/t_jira/bridge_runner.py",
  "scripts/lan_bridge/bridge_errors.py",
  "scripts/lan_bridge/file_queue.py",
  "scripts/lan_bridge/job_payload.py",
  "scripts/lan_bridge/lan_bridge.py",
  "scripts/lan_bridge/syntax.py",
  "scripts/dell_lan/shell_command.py",
];

test("installer packages the Dell bridge runtime the installed launcher runs", async (t) => {
  const temporary = await mkdtemp(join(tmpdir(), "t-jira-bridge-install-"));
  const target = join(temporary, "skills");
  const unrelated = join(temporary, "unrelated-cwd");
  await mkdir(unrelated, { recursive: true });
  t.after(() => rm(temporary, { recursive: true, force: true }));

  const install = spawnSync(
    process.execPath,
    [installer, "--target-root", target, "--no-retire-legacy"],
    { cwd: rootPath, encoding: "utf8" }
  );
  assert.equal(install.status, 0, install.stderr || install.stdout);
  const installed = join(target, "t-jira");
  const manifest = JSON.parse(
    await readFile(join(installed, "runtime-manifest.json"), "utf8")
  );
  for (const relative of BRIDGE_RUNTIME_FILES) {
    assert.ok(
      manifest.files[relative],
      `installed manifest must cover ${relative}`
    );
    const actual = createHash("sha256")
      .update(await readFile(join(installed, relative)))
      .digest("hex");
    assert.equal(actual, manifest.files[relative], `t-jira/${relative}`);
  }

  if (!existsSync(PYTHON)) {
    t.diagnostic(`python interpreter not found: ${PYTHON}`);
    return;
  }
  assert.equal(process.platform, "win32", "the Dell launcher is PowerShell");
  const importCheck = spawnSync(
    PYTHON,
    [
      "-B",
      "-c",
      "import sys; sys.path.insert(0, sys.argv[1]); import bridge_runner",
      join(installed, "scripts", "t_jira"),
    ],
    { cwd: unrelated, encoding: "utf8" }
  );
  assert.equal(
    importCheck.status,
    0,
    `packaged bridge_runner must import its own queue modules: ${importCheck.stderr}`
  );

  const queue = join(temporary, "queue");
  const keyFile = join(temporary, "key.bin");
  await writeFile(keyFile, Buffer.from([...Array(32).keys()]));
  const config = join(temporary, "lan-bridge.json");
  await writeFile(
    config,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: queue,
      key_file: keyFile,
      key_format: "raw",
      dell_python: PYTHON,
      lenovo_jira_working_dir: join(temporary, "lenovo-skills", "t-jira"),
      jira_instance: "jira3",
      wait_seconds: 0.2,
      poll_seconds: 0.02,
    })
  );
  const env = {
    ...process.env,
    JIRA_SESSION_COOKIE: "JSESSIONID=synthetic-stale",
    JIRA_PROTOCOL_TEST_MODE: "",
    JIRA_BASE_URL: "http://127.0.0.1:1",
    T_JIRA_LOCAL: "",
    T_JIRA_MODE: "",
    T_JIRA_NODE: process.execPath,
    T_JIRA_BRIDGE_CONFIG: config,
    T_JIRA_BRIDGE_STATE_DIR: join(temporary, "bridge-state"),
    T_JIRA_LOG_FILE: join(temporary, "t-jira.jsonl"),
  };

  const launched = spawnSync(
    "powershell.exe",
    [
      "-NoProfile",
      "-File",
      join(installed, "scripts", "resolve.ps1"),
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
    ],
    { cwd: unrelated, encoding: "utf8", env, timeout: 120000 }
  );
  assert.equal(
    launched.status,
    1,
    launched.stderr || launched.stdout,
    "installed launcher publishes one signed job and times out waiting locally"
  );
  const pending = JSON.parse(launched.stdout);
  assert.equal(pending.mode, "bridge");
  assert.equal(pending.error.code, "BRIDGE_WAIT_TIMEOUT");
  assert.notEqual(pending.error.code, "bridge_runtime_missing");
  assert.doesNotMatch(`${launched.stdout}${launched.stderr}`, /ERR_MODULE_NOT_FOUND/);
  const jobId = pending.job_id;
  assert.match(jobId, /^[0-9a-f]{32}$/);
  const jobEnvelope = JSON.parse(
    await readFile(join(queue, "jobs", `${jobId}.json`), "utf8")
  );
  assert.equal(jobEnvelope.kind, "job");
  assert.ok(!JSON.stringify(jobEnvelope).includes("synthetic-stale"));
  assert.ok(!JSON.stringify(jobEnvelope).includes("JIRA_SESSION_COOKIE"));

  const receipt = {
    key: "LEL-9",
    fields: { summary: { state: "value", value: "fixture" } },
    completeness: { comprehensive: true, truncated: false },
  };
  const publish = spawnSync(
    PYTHON,
    [
      "-B",
      "-c",
      [
        "import sys, json",
        "sys.path.insert(0, sys.argv[1])",
        "import lan_bridge as bridge",
        "from pathlib import Path",
        "queue, key_file, job, stdout = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]",
        "result = bridge.build_result_payload(job, 'completed', exit_code=0, stdout=stdout, stderr='', started_at='t0', finished_at='t1')",
        "bridge.publish(str(queue / 'results'), job, bridge.seal(result, key_file.read_bytes()))",
      ].join("\n"),
      join(installed, "scripts", "lan_bridge"),
      queue,
      keyFile,
      jobId,
      JSON.stringify(receipt),
    ],
    { encoding: "utf8" }
  );
  assert.equal(publish.status, 0, publish.stderr);

  const recovered = spawnSync(
    "powershell.exe",
    [
      "-NoProfile",
      "-File",
      join(installed, "scripts", "resolve.ps1"),
      "read-fields",
      "--issue",
      "LEL-9",
      "--fields",
      "summary",
      "--job-id",
      jobId,
    ],
    { cwd: unrelated, encoding: "utf8", env, timeout: 120000 }
  );
  assert.equal(recovered.status, 0, recovered.stderr || recovered.stdout);
  const readback = JSON.parse(recovered.stdout);
  assert.equal(readback.recovered, true);
  assert.equal(readback.job_id, jobId);
  assert.equal(
    readback.links.issue.url,
    "https://jira3.tcsbank.ru/browse/LEL-9"
  );
});
