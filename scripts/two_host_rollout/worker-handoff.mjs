// Execute only the post-update checkout's narrow worker handoff route.
import { randomBytes } from "node:crypto";
import { execFileSync, spawnSync } from "node:child_process";
import {
  linkSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import { HANDOFF_TOKEN, verifiedHandoff } from "./worker-handoff-contract.mjs";

export function handoffToken(opts, host, isLatest, usage) {
  const token = opts["--worker-handoff"];
  if (
    token !== undefined &&
    (host !== "lenovo" || !isLatest || !HANDOFF_TOKEN.test(token))
  )
    usage("--worker-handoff requires latest Lenovo and a 32-hex token");
  return token;
}

export function applyWorkerHandoff(
  checkout,
  target,
  token,
  mode,
  run = spawnSync
) {
  const r = run(
    "python",
    [
      join(checkout, "scripts/lenovo_worker/rollout_handoff.py"),
      "schedule",
      "--token",
      token,
      "--sha",
      target,
      "--mode",
      mode,
    ],
    { cwd: checkout, encoding: "utf8", timeout: 240000 }
  );
  let evidence;
  try {
    evidence = JSON.parse(r.stdout);
  } catch {
    return { state: "refused", reason: "worker-handoff-unavailable" };
  }
  if (r.status === 0 && verifiedHandoff(evidence, { target, checkout, token }))
    return evidence;
  // Preserve partial observations, never raw subprocess diagnostics.
  if (evidence?.schema === "lenovo-worker-handoff/1")
    return {
      ...evidence,
      state: "partial",
      reason: evidence.reason ?? "worker-handoff-unverified",
    };
  return { state: "refused", reason: "worker-handoff-unavailable" };
}

function physicalPath(p) {
  const abs = resolve(p);
  try {
    return realpathSync.native ? realpathSync.native(abs) : realpathSync(abs);
  } catch {
    return abs;
  }
}

export function workerRevisionMarkerPath(checkout) {
  const phys = physicalPath(checkout);
  return join(dirname(phys), `${basename(phys)}.worker-revision.json`);
}

function canonicalLocalPath(p) {
  let cur = resolve(p);
  const tail = [];
  while (true) {
    try {
      const real = realpathSync.native
        ? realpathSync.native(cur)
        : realpathSync(cur);
      const full = tail.length ? join(real, ...tail.reverse()) : real;
      return process.platform === "win32" ? full.toLowerCase() : full;
    } catch {
      const parent = dirname(cur);
      if (parent === cur) {
        const full = tail.length ? join(cur, ...tail.reverse()) : cur;
        return process.platform === "win32" ? full.toLowerCase() : full;
      }
      tail.push(basename(cur));
      cur = parent;
    }
  }
}

function isQualifiedAbsolute(p) {
  if (typeof p !== "string" || !isAbsolute(p)) return false;
  if (process.platform === "win32") {
    return /^[a-zA-Z]:[\\/]/.test(p) || p.startsWith("\\\\");
  }
  return true;
}

export function sameLocalPath(a, b) {
  if (canonicalLocalPath(a) === canonicalLocalPath(b)) return true;
  try {
    const sa = lstatSync(a, { bigint: true });
    const sb = lstatSync(b, { bigint: true });
    return sa.dev === sb.dev && sa.ino === sb.ino && sa.ino !== 0n;
  } catch {
    return false;
  }
}

export function assertReceiptPathSafe(receiptPath, checkout, usage) {
  try {
    if (lstatSync(receiptPath).isSymbolicLink()) {
      usage("--receipt must not be a symbolic link");
    }
  } catch (err) {
    if (err?.code !== "ENOENT") throw err;
  }
  const markerPath = workerRevisionMarkerPath(checkout);
  if (
    sameLocalPath(receiptPath, markerPath) ||
    sameLocalPath(receiptPath, `${markerPath}.updating`)
  ) {
    usage("--receipt must not match the worker revision marker path");
  }
}

function isOwnedMarkerFile(filePath, physCheckout) {
  let prev;
  try {
    prev = JSON.parse(readFileSync(filePath, "utf8"));
  } catch {
    return false;
  }
  const ownedSchema =
    prev?.schema === "lenovo-worker-revision/1" ||
    (prev?.schema === "two-host-rollout-host/1" && prev?.host === "lenovo");
  return (
    ownedSchema &&
    isQualifiedAbsolute(prev.checkout) &&
    sameLocalPath(prev.checkout, physCheckout)
  );
}

function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err?.code === "EPERM";
  }
}

function acquireUpdatingLock(
  updatingPath,
  physCheckout,
  { beforeRecover } = {}
) {
  const token = randomBytes(12).toString("hex");
  const payload = `${JSON.stringify({
    schema: "lenovo-worker-revision-updating/1",
    pid: process.pid,
    token,
    checkout: physCheckout,
  })}\n`;
  try {
    writeFileSync(updatingPath, payload, { encoding: "utf8", flag: "wx" });
    return token;
  } catch (err) {
    if (err?.code !== "EEXIST") throw err;
  }
  const recoverDir = `${updatingPath}.recover`;
  const recoverOwnerPath = join(recoverDir, "owner.json");
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      mkdirSync(recoverDir);
      writeFileSync(
        recoverOwnerPath,
        `${JSON.stringify({ pid: process.pid, checkout: physCheckout })}\n`,
        "utf8"
      );
      break;
    } catch (err) {
      if (err?.code !== "EEXIST" || attempt === 1) {
        if (err?.code === "EEXIST") throw new Error("revision-marker-busy");
        throw err;
      }
      let ownerAlive = false;
      try {
        const owner = JSON.parse(readFileSync(recoverOwnerPath, "utf8"));
        if (owner && Number.isInteger(owner.pid) && isPidAlive(owner.pid)) {
          ownerAlive = true;
        }
      } catch {
        /* empty or partial recover dir from a crash before owner.json write */
      }
      if (ownerAlive) throw new Error("revision-marker-busy");
      rmSync(recoverDir, { recursive: true, force: true });
    }
  }
  try {
    if (beforeRecover) beforeRecover(updatingPath);
    let ust;
    try {
      ust = lstatSync(updatingPath);
    } catch (err) {
      if (err?.code === "ENOENT") {
        writeFileSync(updatingPath, payload, { encoding: "utf8", flag: "wx" });
        return token;
      }
      throw err;
    }
    if (ust.isSymbolicLink() || !ust.isFile()) {
      throw new Error("revision-marker-conflict");
    }
    let prev;
    try {
      prev = JSON.parse(readFileSync(updatingPath, "utf8"));
    } catch {
      throw new Error("revision-marker-conflict");
    }
    if (
      prev?.schema !== "lenovo-worker-revision-updating/1" ||
      !Number.isInteger(prev?.pid) ||
      prev.pid <= 0 ||
      !isQualifiedAbsolute(prev?.checkout) ||
      !sameLocalPath(prev.checkout, physCheckout)
    ) {
      throw new Error("revision-marker-conflict");
    }
    if (isPidAlive(prev.pid)) {
      throw new Error("revision-marker-busy");
    }
    const nextLockTmp = `${updatingPath}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
    let createdNext = false;
    try {
      writeFileSync(nextLockTmp, payload, { encoding: "utf8", flag: "wx" });
      createdNext = true;
      renameSync(nextLockTmp, updatingPath);
      createdNext = false;
    } finally {
      if (createdNext) rmSync(nextLockTmp, { force: true });
    }
    return token;
  } finally {
    rmSync(recoverDir, { recursive: true, force: true });
  }
}

function releaseUpdatingLock(updatingPath, token) {
  try {
    const cur = JSON.parse(readFileSync(updatingPath, "utf8"));
    if (cur?.token === token) {
      rmSync(updatingPath, { force: true });
    }
  } catch {
    /* never remove an unverified or foreign lock */
  }
}

export function pinLenovoRevisionMarker(
  checkout,
  target,
  { beforeCreate, beforeReplace, beforeRecover } = {}
) {
  const physCheckout = physicalPath(checkout);
  const git = (args) =>
    execFileSync("git", args, { cwd: physCheckout, encoding: "utf8" }).trim();
  const assertCheckoutMatches = () => {
    const originMain = git([
      "rev-parse",
      "--verify",
      "refs/remotes/origin/main",
    ]);
    const head = git(["rev-parse", "--verify", "HEAD"]);
    let branch = "";
    try {
      branch = git(["symbolic-ref", "--short", "HEAD"]);
    } catch {
      branch = "";
    }
    const clean = git(["status", "--porcelain"]) === "";
    if (
      originMain !== target ||
      head !== target ||
      branch !== "main" ||
      !clean
    ) {
      throw new Error("revision-marker-stale");
    }
  };
  assertCheckoutMatches();
  const markerPath = workerRevisionMarkerPath(physCheckout);
  const markerData = {
    schema: "lenovo-worker-revision/1",
    verdict: "updated",
    checkout: physCheckout,
    head: target,
    targetSha: target,
    originMain: target,
    branch: "main",
    clean: true,
  };
  let exists = false;
  try {
    const st = lstatSync(markerPath);
    if (st.isSymbolicLink() || !st.isFile()) {
      throw new Error("revision-marker-conflict");
    }
    exists = true;
  } catch (err) {
    if (err?.code !== "ENOENT") throw err;
  }
  if (exists && !isOwnedMarkerFile(markerPath, physCheckout)) {
    throw new Error("revision-marker-conflict");
  }
  const serialized = `${JSON.stringify(markerData)}\n`;
  const tmpPath = `${markerPath}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
  let createdTmp = false;
  try {
    writeFileSync(tmpPath, serialized, { encoding: "utf8", flag: "wx" });
    createdTmp = true;
    if (readFileSync(tmpPath, "utf8") !== serialized) {
      throw new Error("revision-marker-unverified");
    }
    const updatingPath = `${markerPath}.updating`;
    const lockToken = acquireUpdatingLock(updatingPath, physCheckout, {
      beforeRecover,
    });
    let keepUpdating = false;
    try {
      if (!exists) {
        if (beforeCreate) beforeCreate(markerPath);
        linkSync(tmpPath, markerPath);
      } else {
        if (beforeReplace) beforeReplace(markerPath);
        const curSt = lstatSync(markerPath);
        if (curSt.isSymbolicLink() || !curSt.isFile()) {
          throw new Error("revision-marker-conflict");
        }
        const backupPath = `${markerPath}.${process.pid}.${randomBytes(6).toString("hex")}.bak`;
        renameSync(markerPath, backupPath);
        let movedToBackup = true;
        const restoreBackup = () => {
          try {
            const bst = lstatSync(backupPath);
            if (bst.isFile() && !bst.isSymbolicLink()) {
              linkSync(backupPath, markerPath);
              rmSync(backupPath, { force: true });
            } else {
              let occupied = true;
              try {
                lstatSync(markerPath);
              } catch (e) {
                if (e?.code === "ENOENT") occupied = false;
              }
              if (!occupied) renameSync(backupPath, markerPath);
            }
          } catch {
            try {
              lstatSync(markerPath);
            } catch (e) {
              if (e?.code === "ENOENT") keepUpdating = true;
            }
          }
        };
        try {
          const bst = lstatSync(backupPath);
          if (
            bst.isSymbolicLink() ||
            !bst.isFile() ||
            !isOwnedMarkerFile(backupPath, physCheckout)
          ) {
            restoreBackup();
            movedToBackup = false;
            throw new Error("revision-marker-conflict");
          }
          if (beforeCreate) beforeCreate(markerPath);
          linkSync(tmpPath, markerPath);
          rmSync(backupPath, { force: true });
          movedToBackup = false;
        } catch (err) {
          if (movedToBackup) restoreBackup();
          throw err;
        }
      }
    } finally {
      if (!keepUpdating) releaseUpdatingLock(updatingPath, lockToken);
    }
  } finally {
    if (createdTmp) rmSync(tmpPath, { force: true });
  }
  const readback = JSON.parse(readFileSync(markerPath, "utf8"));
  if (
    readback?.schema !== markerData.schema ||
    readback?.verdict !== markerData.verdict ||
    readback?.head !== target ||
    readback?.targetSha !== target ||
    readback?.originMain !== target ||
    readback?.branch !== "main" ||
    readback?.clean !== true ||
    readback?.checkout !== physCheckout
  ) {
    throw new Error("revision-marker-unverified");
  }
  assertCheckoutMatches();
}
