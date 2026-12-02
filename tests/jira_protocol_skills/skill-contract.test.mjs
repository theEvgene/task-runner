import assert from "node:assert/strict";
import { createHash } from "node:crypto";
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
