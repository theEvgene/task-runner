import { equal, match, ok } from "node:assert";
import { createHash } from "node:crypto";
import { spawn, spawnSync } from "node:child_process";
import {
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const SETUP_SCRIPT = join(
  REPO_ROOT,
  "scripts",
  "dell_env",
  "setup-worktree-deps.ps1"
);
const PORT_GUARD_SCRIPT = join(
  REPO_ROOT,
  "scripts",
  "dell_env",
  "check-playwright-port.ps1"
);
const POWERSHELL = "powershell.exe";

function runPs(scriptPath, args = []) {
  return spawnSync(
    POWERSHELL,
    ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", scriptPath, ...args],
    { encoding: "utf8" }
  );
}

function sha256Upper(text) {
  return createHash("sha256").update(text, "utf8").digest("hex").toUpperCase();
}

function makeTempDir(prefix) {
  return mkdtempSync(join(tmpdir(), prefix));
}

function getFreePort() {
  return new Promise((resolvePort, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      server.close((err) => (err ? reject(err) : resolvePort(port)));
    });
  });
}

function startListenerChild(scriptFile, port) {
  return new Promise((resolveChild, reject) => {
    const child = spawn(process.execPath, [scriptFile, String(port)], {
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`Listener timed out: ${stderr}`));
    }, 5000);

    child.stdout.on("data", (chunk) => {
      if (chunk.toString("utf8").includes("LISTENING")) {
        clearTimeout(timer);
        resolveChild(child);
      }
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString("utf8");
    });
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Listener exited early (${code}): ${stderr}`));
    });
  });
}

test("setup-worktree-deps attaches exact by-lock junction and is idempotent", () => {
  const root = makeTempDir("dell-env-bylock-");
  try {
    const cacheRoot = join(root, "cache");
    const worktree = join(root, "worktree");
    mkdirSync(worktree, { recursive: true });
    const lockBody = '{"name":"demo","lockfileVersion":3}\n';
    writeFileSync(join(worktree, "package-lock.json"), lockBody, "utf8");
    const sha = sha256Upper(lockBody);

    const cachedNm = join(cacheRoot, "by-lock", sha, "node_modules");
    mkdirSync(cachedNm, { recursive: true });
    writeFileSync(join(cachedNm, "marker.txt"), "exact-cache", "utf8");

    const first = runPs(SETUP_SCRIPT, [
      "-WorktreePath",
      worktree,
      "-CacheRoot",
      cacheRoot,
      "-NoOnlineInstall",
    ]);
    equal(first.status, 0, first.stderr || first.stdout);
    match(first.stdout, /exact by-lock SHA256/);

    const attachedNm = join(worktree, "node_modules");
    ok(lstatSync(attachedNm).isSymbolicLink(), "node_modules is a junction");
    equal(realpathSync(attachedNm), realpathSync(cachedNm));
    equal(readFileSync(join(attachedNm, "marker.txt"), "utf8"), "exact-cache");

    const second = runPs(SETUP_SCRIPT, [
      "-WorktreePath",
      worktree,
      "-CacheRoot",
      cacheRoot,
      "-NoOnlineInstall",
    ]);
    equal(second.status, 0, second.stderr || second.stdout);
    match(second.stdout, /already exists/);
    equal(realpathSync(attachedNm), realpathSync(cachedNm));
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("setup-worktree-deps is idempotent when node_modules is a real directory", () => {
  const root = makeTempDir("dell-env-realdir-");
  try {
    const cacheRoot = join(root, "cache");
    const worktree = join(root, "worktree");
    const nm = join(worktree, "node_modules");
    mkdirSync(nm, { recursive: true });
    writeFileSync(join(worktree, "package-lock.json"), "{}", "utf8");
    writeFileSync(join(nm, "keep.txt"), "local", "utf8");

    const res = runPs(SETUP_SCRIPT, [
      "-WorktreePath",
      worktree,
      "-CacheRoot",
      cacheRoot,
      "-NoOnlineInstall",
    ]);
    equal(res.status, 0, res.stderr || res.stdout);
    match(res.stdout, /real directory/);
    equal(lstatSync(nm).isSymbolicLink(), false);
    equal(readFileSync(join(nm, "keep.txt"), "utf8"), "local");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("setup-worktree-deps attaches offline-compat match and fallback warning", () => {
  const root = makeTempDir("dell-env-offline-");
  try {
    const cacheRoot = join(root, "cache");
    const profileNm = join(
      cacheRoot,
      "profiles",
      "feat-offline",
      "node_modules"
    );
    mkdirSync(profileNm, { recursive: true });
    writeFileSync(join(profileNm, "offline.txt"), "ok", "utf8");

    const exactLock = '{"name":"match","lockfileVersion":3}\n';
    const exactSha = sha256Upper(exactLock);
    writeFileSync(
      join(cacheRoot, "manifest.json"),
      JSON.stringify({
        schemaVersion: 1,
        profiles: {
          "feat-offline": {
            nodeModulesPath: profileNm,
            lockfileSha256: exactSha,
            snapshotKind: "offline-compat",
            notes: "Offline snapshot note",
          },
        },
      }),
      "utf8"
    );

    const matchingWt = join(root, "wt-match");
    mkdirSync(matchingWt, { recursive: true });
    writeFileSync(join(matchingWt, "package-lock.json"), exactLock, "utf8");

    const matchRes = runPs(SETUP_SCRIPT, [
      "-WorktreePath",
      matchingWt,
      "-CacheRoot",
      cacheRoot,
      "-NoOnlineInstall",
    ]);
    equal(matchRes.status, 0, matchRes.stderr || matchRes.stdout);
    match(matchRes.stdout, /snapshotKind=offline-compat/);
    match(matchRes.stdout, /Do NOT run 'npm install'/);
    equal(
      realpathSync(join(matchingWt, "node_modules")),
      realpathSync(profileNm)
    );

    const mismatchWt = join(root, "wt-mismatch");
    mkdirSync(mismatchWt, { recursive: true });
    writeFileSync(
      join(mismatchWt, "package-lock.json"),
      '{"other":true}\n',
      "utf8"
    );

    const mismatchRes = runPs(SETUP_SCRIPT, [
      "-WorktreePath",
      mismatchWt,
      "-CacheRoot",
      cacheRoot,
      "-NoOnlineInstall",
    ]);
    equal(mismatchRes.status, 0, mismatchRes.stderr || mismatchRes.stdout);
    match(mismatchRes.stdout, /WARNING: lockfile SHA256 mismatch/);
    match(mismatchRes.stdout, /Do NOT run 'npm install'/);
    equal(
      realpathSync(join(mismatchWt, "node_modules")),
      realpathSync(profileNm)
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("check-playwright-port returns 0 for free port and 2 for foreign listener", async () => {
  const root = makeTempDir("dell-env-port-");
  const freePort = await getFreePort();
  const foreignWt = join(root, "repo-feature-worktrees", "feat-1");
  const prefixTrapWt = join(root, "repo");
  mkdirSync(foreignWt, { recursive: true });
  mkdirSync(prefixTrapWt, { recursive: true });

  const freeRes = runPs(PORT_GUARD_SCRIPT, [
    "-Port",
    String(freePort),
    "-WorktreePath",
    prefixTrapWt,
    "-Json",
  ]);
  equal(freeRes.status, 0, freeRes.stderr || freeRes.stdout);
  const freeJson = JSON.parse(freeRes.stdout);
  equal(freeJson.status, "free");

  const listenScript = join(foreignWt, "listen.mjs");
  writeFileSync(
    listenScript,
    [
      'import { createServer } from "node:net";',
      "const port = Number(process.argv[2]);",
      "const s = createServer();",
      's.listen(port, "127.0.0.1", () => process.stdout.write("LISTENING\\n"));',
      'process.on("SIGTERM", () => process.exit(0));',
    ].join("\n"),
    "utf8"
  );

  const busyPort = await getFreePort();
  const child = await startListenerChild(listenScript, busyPort);
  try {
    const blockedRes = runPs(PORT_GUARD_SCRIPT, [
      "-Port",
      String(busyPort),
      "-WorktreePath",
      prefixTrapWt,
      "-Json",
    ]);
    equal(blockedRes.status, 2, blockedRes.stderr || blockedRes.stdout);
    const blockedJson = JSON.parse(blockedRes.stdout);
    equal(blockedJson.status, "blocked");
    equal(blockedJson.listeners[0].pid, child.pid);
    equal(blockedJson.listeners[0].ownedByWorktree, false);

    const ownedRes = runPs(PORT_GUARD_SCRIPT, [
      "-Port",
      String(busyPort),
      "-WorktreePath",
      foreignWt,
      "-Json",
    ]);
    equal(ownedRes.status, 0, ownedRes.stderr || ownedRes.stdout);
    const ownedJson = JSON.parse(ownedRes.stdout);
    equal(ownedJson.status, "owned");
    equal(ownedJson.listeners[0].ownedByWorktree, true);
  } finally {
    child.kill();
    await new Promise((r) => child.once("exit", r));
    rmSync(root, { recursive: true, force: true });
  }
});
