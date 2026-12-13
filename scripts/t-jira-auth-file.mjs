// Readable managed session file: plain JSON owned by the current Windows user,
// authenticated with the profile key. Encryption was superseded by explicit
// user decision; no plaintext is written before the owner-only ACL assertion.
import { createHash, randomUUID } from "node:crypto";
import {
  closeSync,
  fstatSync,
  fsyncSync,
  lstatSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeSync,
} from "node:fs";
import { join } from "node:path";
import {
  ManagedAuthError,
  MAX_SESSION_MS,
  sessionValues,
} from "./t-jira-auth-core.mjs";
import { createLoginGuard } from "./t-jira-auth-otp.mjs";
import {
  MAX_STORE_BYTES,
  SESSION_FILE,
  assertOwnerOnly,
  checkStorePath,
  decodeSession,
  encodeSession,
  hasSessionDirectory,
  protectTemporary,
  resolvePrivateDirectory,
  resolveSessionStore,
} from "./t-jira-auth-storage.mjs";

export { privateAclScript } from "./t-jira-auth-storage.mjs";

const config = () =>
  new ManagedAuthError(
    "JIRA_AUTH_CONFIG",
    "Local Windows session store is not configured"
  );
const unavailable = () =>
  new ManagedAuthError(
    "JIRA_AUTH_LOCAL_UNAVAILABLE",
    "Local Windows session store unavailable"
  );
const required = () => new ManagedAuthError();
const samePath = (left, right) =>
  typeof left === "string" &&
  typeof right === "string" &&
  left.replace(/\//g, "\\").toLowerCase() ===
    right.replace(/\//g, "\\").toLowerCase();
// The stored object is kept unchanged, including epoch: the caller decides
// whether the durable session still belongs to the current worker.
function recordValue(value, binding, now) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const keys = Object.keys(value).sort().join();
  if (
    keys !== "binding,cookie,epoch,expiresAt,id" &&
    keys !== "atlToken,binding,cookie,epoch,expiresAt,id"
  )
    return false;
  if (typeof value.id !== "string" || !value.id || value.id.length > 64)
    return false;
  if (
    value.binding !== binding ||
    typeof value.epoch !== "string" ||
    !value.epoch ||
    value.epoch.length > 128
  )
    return false;
  if (
    !Number.isSafeInteger(value.expiresAt) ||
    value.expiresAt <= now ||
    value.expiresAt > now + MAX_SESSION_MS
  )
    return false;
  try {
    sessionValues(value);
    return true;
  } catch {
    return false;
  }
}
function sessionPath(store) {
  const path = join(store, SESSION_FILE);
  try {
    if (lstatSync(path).isSymbolicLink()) throw config();
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  return path;
}
export function fileVault(profile, state, now = Date.now) {
  let store, path, identity, initError;
  try {
    const candidate = profile?.sessionDirectory
      ? profile.sessionDirectory()
      : (profile?.storeRoot ?? profile?.root);
    store = resolveSessionStore(candidate);
    path = sessionPath(store);
    identity = lstatSync(store, { bigint: true });
  } catch (error) {
    if (!profile?.sessionDirectory) throw error;
    // Keep profile-side revocation available even if Documents is offline.
    initError = config();
  }
  const root =
    store && samePath(store, profile?.root)
      ? store
      : resolvePrivateDirectory(profile?.root);
  const binding = profile?.binding;
  if (typeof binding !== "string" || !binding || binding.length > 128)
    throw config();
  const key = profile?.key;
  if (!Buffer.isBuffer(key) || key.length !== 32) throw config();
  function recheck() {
    if (initError) throw initError;
    checkStorePath(store);
    const current = lstatSync(store, { bigint: true });
    if (identity.ino !== current.ino || identity.dev !== current.dev)
      throw config();
  }
  function cleanInterrupted() {
    recheck();
    for (const name of readdirSync(store)) {
      if (
        !/^session\.txt\.[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}\.tmp$/.test(
          name
        )
      )
        continue;
      const tmp = join(store, name);
      if (!lstatSync(tmp).isFile()) throw config();
      unlinkSync(tmp);
    }
  }
  const lock = join(root, "login.lock");
  const guard = createLoginGuard(lock, state);
  // Every login creates a fresh UUID. Revocation needs no free space and
  // never touches a replacement, even when another process holds login.lock.
  const permit = (id) =>
    join(
      root,
      "session-valid-" + createHash("sha256").update(id).digest("hex")
    );
  function prune(currentId) {
    const keep = currentId && permit(currentId);
    try {
      for (const name of readdirSync(root)) {
        if (!/^session-valid-[a-f0-9]{64}$/.test(name)) continue;
        const marker = join(root, name);
        if (marker === keep) continue;
        try {
          unlinkSync(marker);
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
        }
      }
    } catch {
      throw unavailable();
    }
  }
  function remove() {
    recheck();
    try {
      unlinkSync(path);
    } catch (error) {
      if (error.code !== "ENOENT") throw unavailable();
    }
  }
  function clearDocuments() {
    if (initError && profile.cleanupRoot) {
      // Offline worker paths allow removal only. Never create or change ACLs.
      store = profile.cleanupRoot;
      if (!hasSessionDirectory(store)) return;
      assertOwnerOnly(store);
      identity = lstatSync(store, { bigint: true });
      path = sessionPath(store);
      try {
        const info = lstatSync(path);
        if (!info.isFile() || info.nlink !== 1 || info.size > MAX_STORE_BYTES)
          throw config();
        assertOwnerOnly(path);
        if (decodeSession(readFileSync(path), key).binding !== binding)
          throw config();
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
      }
      const saved = initError;
      try {
        initError = undefined;
        remove();
        cleanInterrupted();
      } finally {
        initError = saved;
      }
      return;
    }
    remove();
    cleanInterrupted();
  }
  function clearLegacy() {
    const old = join(root, "session.aesgcm");
    try {
      const info = lstatSync(old);
      if (
        !info.isFile() ||
        info.nlink !== 1 ||
        info.size > MAX_STORE_BYTES ||
        !readFileSync(old).subarray(0, 8).equals(Buffer.from("TJAF2/1\n"))
      )
        throw config();
      unlinkSync(old);
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
  }
  function read(strict = false) {
    recheck();
    let stat;
    try {
      stat = lstatSync(path);
    } catch (error) {
      if (error.code === "ENOENT" && strict) return null;
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    if (
      !stat.isFile() ||
      stat.nlink !== 1 ||
      stat.isSymbolicLink() ||
      stat.size > MAX_STORE_BYTES
    )
      throw required();
    assertOwnerOnly(store, path);
    let raw;
    try {
      raw = readFileSync(path);
    } catch (error) {
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    let value;
    try {
      value = decodeSession(raw, key);
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      throw required();
    }
    if (
      strict &&
      value?.expiresAt <= now() &&
      recordValue(value, binding, value.expiresAt - 1)
    )
      return null;
    if (!recordValue(value, binding, now())) throw required();
    try {
      const current = lstatSync(path);
      if (
        !current.isFile() ||
        current.size !== raw.length ||
        !readFileSync(path).equals(raw)
      )
        throw required();
      // Interrupted replacement may leave two permits. Neither is trusted.
      const live = readdirSync(root).filter((name) =>
        /^session-valid-[a-f0-9]{64}$/.test(name)
      );
      if (strict && live.length === 0) return null;
      const marker = lstatSync(permit(value.id));
      if (!marker.isFile() || marker.size !== 0) throw required();
      if (live.length !== 1 || join(root, live[0]) !== permit(value.id))
        throw required();
    } catch (error) {
      if (error instanceof ManagedAuthError) throw error;
      if (error.code === "ENOENT") throw required();
      throw unavailable();
    }
    return value;
  }
  return {
    preflight() {
      recheck();
    },
    loadForRecovery() {
      try {
        return read(true);
      } catch {
        throw unavailable();
      }
    },
    load() {
      return read();
    },
    save(value, beforePublish) {
      if (!recordValue(value, binding, now()))
        throw new ManagedAuthError(
          "JIRA_AUTH_PROVIDER_RESULT",
          "Login provider returned an invalid session"
        );
      const bytes = encodeSession(value, key);
      const tmp = `${path}.${randomUUID()}.tmp`;
      let fd;
      try {
        cleanInterrupted();
        fd = openSync(tmp, "wx", 0o600);
        // The file exists but is still empty: assert the owner-only ACL before
        // any plaintext reaches it.
        protectTemporary(store, tmp);
        recheck();
        const handle = fstatSync(fd, { bigint: true });
        const entry = lstatSync(tmp, { bigint: true });
        if (
          handle.nlink !== 1n ||
          handle.ino !== entry.ino ||
          handle.dev !== entry.dev
        )
          throw config();
        if (writeSync(fd, bytes) !== bytes.length) throw unavailable();
        fsyncSync(fd);
        closeSync(fd);
        fd = undefined;
        try {
          if (lstatSync(path).isSymbolicLink()) throw config();
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
        }
        recheck();
        assertOwnerOnly(store, tmp);
        if (!readFileSync(tmp).equals(bytes)) throw unavailable();
        beforePublish?.();
        assertOwnerOnly(store, tmp);
        recheck();
        const final = lstatSync(tmp, { bigint: true });
        if (
          final.ino !== handle.ino ||
          final.dev !== handle.dev ||
          final.nlink !== 1n ||
          !readFileSync(tmp).equals(bytes)
        )
          throw unavailable();
        const marker = permit(value.id);
        closeSync(openSync(marker, "wx", 0o600));
        try {
          // Bracket the final ACL and byte readback with generation proofs.
          beforePublish?.();
          recheck();
          if (value.expiresAt <= now()) throw required();
          renameSync(tmp, path);
        } catch (error) {
          unlinkSync(marker);
          throw error;
        }
        prune(value.id);
        return { publishedId: value.id };
      } catch (error) {
        if (error instanceof ManagedAuthError) throw error;
        throw unavailable();
      } finally {
        if (fd !== undefined) {
          try {
            closeSync(fd);
          } catch {}
        }
        try {
          recheck();
          unlinkSync(tmp);
        } catch {}
      }
    },
    clear() {
      return guard.clear(() => {
        let failure;
        for (const action of [prune, clearLegacy, clearDocuments]) {
          try {
            action();
          } catch (error) {
            failure ??= error;
          }
        }
        if (failure) throw failure;
      });
    },
    invalidate(id) {
      if (typeof id !== "string" || !id) return;
      try {
        unlinkSync(permit(id));
      } catch (error) {
        if (error.code !== "ENOENT") throw unavailable();
      }
    },
    exclusive: guard.exclusive,
  };
}
