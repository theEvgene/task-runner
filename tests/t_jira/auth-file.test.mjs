import test from "node:test";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import {
  createSessionManager,
  ManagedAuthError,
} from "../../scripts/t-jira-auth-core.mjs";
import { fileVault } from "../../scripts/t-jira-auth-file.mjs";

const windows = process.platform === "win32";
const NOW = 1_700_000_000_000;
const BINDING = "b".repeat(64);
const KEY = Buffer.alloc(32, 0x5a);
const OTHER_KEY = Buffer.alloc(32, 0x33);
const FILE = "session.aesgcm";
const MODULE = new URL("../../scripts/t-jira-auth-file.mjs", import.meta.url)
  .href;
const session = (id = "session-1") => ({
  id,
  binding: BINDING,
  epoch: BINDING,
  expiresAt: NOW + 3_600_000,
  cookie: "JSESSIONID=synthetic-restart-secret",
  atlToken: "synthetic-atl-secret",
});
const clock = () => NOW;

test(
  "expiry during final validation prevents publication",
  { skip: !windows },
  (t) => {
    let time = NOW;
    const root = privateRoot(t);
    const vault = fileVault(
      { root, binding: BINDING, key: KEY },
      null,
      () => time
    );
    const saved = session();
    assert.throws(
      () =>
        vault.save(saved, () => {
          time = saved.expiresAt;
        }),
      { code: "JIRA_AUTH_REQUIRED" }
    );
    assert.equal(
      readdirSync(root).some((name) => name.startsWith("session-valid-")),
      false
    );
  }
);

function privateRoot(t) {
  const root = mkdtempSync(join(process.env.LOCALAPPDATA, "t-jira-auth-file-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const icacls = join(
    process.env.SystemRoot ?? "C:\\Windows",
    "System32",
    "icacls.exe"
  );
  const user = process.env.USERNAME ?? process.env.USER;
  const result = spawnSync(
    icacls,
    [root, "/inheritance:r", "/grant:r", `${user}:(OI)(CI)F`],
    { encoding: "utf8" }
  );
  assert.equal(result.status, 0, result.stdout);
  return root;
}
const authRequired = (error) =>
  error instanceof ManagedAuthError && error.code === "JIRA_AUTH_REQUIRED";

test(
  "AES-256-GCM vault keeps the saved session unchanged across a real process restart",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    const saved = session("11111111-1111-4111-8111-111111111111");
    await vault.save(saved);
    assert.deepEqual(vault.load(), saved);
    const file = join(root, FILE);
    const raw = readFileSync(file);
    for (const secret of [
      "synthetic-restart-secret",
      "synthetic-atl-secret",
      saved.id,
    ])
      assert.equal(raw.includes(secret), false);
    // A second process unlocks the same record from the profile key alone.
    const child = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "--eval",
        `import { fileVault } from ${JSON.stringify(MODULE)};
const [root, binding, key] = process.argv.slice(1);
process.stdout.write(JSON.stringify(fileVault({ root, binding, key: Buffer.from(key, "hex") }, null, () => ${NOW}).load()));`,
        root,
        BINDING,
        KEY.toString("hex"),
      ],
      { encoding: "utf8" }
    );
    assert.equal(child.status, 0, child.stderr);
    assert.deepEqual(JSON.parse(child.stdout), saved);
    assert.equal(JSON.parse(child.stdout).epoch, BINDING);
  }
);

test(
  "AES-256-GCM vault seals each save with a fresh nonce",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    const file = join(root, FILE);
    const saved = session("session-nonce");
    await vault.save(saved);
    const first = readFileSync(file);
    await vault.exclusive(() => vault.clear());
    await vault.save(saved);
    const second = readFileSync(file);
    assert.equal(first.length, second.length);
    assert.notEqual(first.equals(second), true);
    assert.deepEqual(vault.load(), saved);
  }
);

test(
  "a rejected session stays rejected when a concurrent login only reuses it",
  { skip: !windows },
  async (t) => {
    const profile = { root: privateRoot(t), binding: BINDING, key: KEY };
    const owner = fileVault(profile, null, clock);
    const reader = fileVault(profile, null, clock);
    await owner.exclusive(() => owner.save(session("old")));
    await owner.exclusive(() => {
      assert.equal(owner.load().id, "old");
      reader.invalidate("old");
    });
    assert.throws(() => owner.load(), authRequired);
    await owner.exclusive(() => owner.save(session("new")));
    assert.equal(reader.load().id, "new");
    assert.equal(readdirSync(profile.root).length, 2);
    await owner.exclusive(() => reader.invalidate("new"));
    await owner.exclusive(() => owner.clear());
    assert.deepEqual(readdirSync(profile.root), []);
  }
);

test(
  "stale invalidation cannot race a replacement login",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const profile = { root, binding: BINDING, key: KEY };
    const writer = fileVault(profile, null, clock);
    await writer.exclusive(() => writer.save(session("old")));
    const reader = fileVault(profile, null, clock);
    const read = t.mock.method(fs, "readFileSync", () => {
      throw Object.assign(new Error("locked"), { code: "EBUSY" });
    });
    syncBuiltinESMExports();
    try {
      reader.invalidate("old");
      assert.equal(read.mock.callCount(), 0);
    } finally {
      read.mock.restore();
      syncBuiltinESMExports();
    }
    assert.throws(() => writer.load(), authRequired);
    await writer.exclusive(() => {
      writer.save(session("new"));
      reader.invalidate("old");
    });
    assert.equal(writer.load().id, "new");
  }
);

test(
  "pruning during replacement cannot revive the old ciphertext",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const profile = { root, binding: BINDING, key: KEY };
    const writer = fileVault(profile, null, clock);
    const reader = fileVault(profile, null, clock);
    await writer.save(session("old"));
    const marker = join(
      root,
      "session-valid-" + createHash("sha256").update("old").digest("hex")
    );
    assert.equal(existsSync(marker), true);
    const lstat = fs.lstatSync;
    let replaced = false;
    const stat = t.mock.method(fs, "lstatSync", (target, ...args) => {
      if (!replaced && String(target) === marker) {
        replaced = true;
        // A replacement login prunes the old marker after the reader has
        // already decrypted the old file.
        writer.save(session("new"));
      }
      return lstat(target, ...args);
    });
    syncBuiltinESMExports();
    try {
      assert.throws(() => reader.load(), authRequired);
    } finally {
      stat.mock.restore();
      syncBuiltinESMExports();
    }
    assert.equal(replaced, true);
    assert.equal(reader.load().id, "new");
  }
);

test(
  "pending record cannot be read before final worker validation",
  { skip: !windows },
  (t) => {
    const profile = { root: privateRoot(t), binding: BINDING, key: KEY };
    const vault = fileVault(profile, null, clock);
    const reader = fileVault(profile, null, clock);
    let visible;
    assert.throws(() =>
      vault.save(session("pending"), () => {
        try {
          visible = reader.load();
        } catch (error) {
          visible = error.code;
        }
        throw Error("worker rotated");
      })
    );
    assert.equal(visible, "JIRA_AUTH_REQUIRED");
    assert.throws(() => reader.load(), { code: "JIRA_AUTH_REQUIRED" });
  }
);

test(
  "an interrupted replacement preserves the previous file until operator recovery",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    await vault.exclusive(() => vault.save(session("old")));
    const rename = t.mock.method(fs, "renameSync", () => {
      throw Object.assign(new Error("locked"), { code: "EBUSY" });
    });
    syncBuiltinESMExports();
    try {
      await assert.rejects(
        vault.exclusive(() => vault.save(session("new"))),
        {
          code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
        }
      );
      assert.equal(vault.load().id, "old");
    } finally {
      rename.mock.restore();
      syncBuiltinESMExports();
    }
    await vault.exclusive(() => vault.save(session("new")));
    assert.equal(vault.load().id, "new");
  }
);

test(
  "disk quota exhaustion cannot prevent revocation during concurrent reuse",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    await vault.save(session("old"));
    await vault.exclusive(() => {
      const write = t.mock.method(fs, "writeFileSync", () => {
        throw Object.assign(new Error("full"), { code: "ENOSPC" });
      });
      syncBuiltinESMExports();
      try {
        vault.invalidate("old");
        assert.throws(() => vault.load(), authRequired);
      } finally {
        write.mock.restore();
        syncBuiltinESMExports();
      }
    });
    await vault.save(session("new"));
    vault.invalidate("old");
    assert.equal(vault.load().id, "new");
  }
);

test(
  "AES-256-GCM vault keeps the login lock, conditional invalidate and close pause",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const state = {
      pauses: 0,
      broken: false,
      pause() {
        if (this.broken) throw new Error("pause-broken");
        this.pauses++;
      },
    };
    const vault = fileVault({ root, binding: BINDING, key: KEY }, state, clock);
    const lock = join(root, "login.lock");
    await vault.exclusive(async () => {
      assert.equal(existsSync(lock), true);
      await assert.rejects(
        vault.exclusive(async () => {}),
        (error) => error.code === "JIRA_AUTH_BUSY"
      );
    });
    assert.equal(existsSync(lock), false);
    await vault.save(session("session-1"));
    vault.invalidate("session-2");
    assert.equal(vault.load().id, "session-1");
    vault.invalidate("session-1");
    assert.throws(() => vault.load(), authRequired);
    await vault.save(session("session-1"));
    await vault.exclusive(() => vault.clear());
    assert.equal(state.pauses, 1);
    assert.throws(() => vault.load(), authRequired);
    await vault.save(session("session-3"));
    state.broken = true;
    await assert.rejects(
      vault.exclusive(() => vault.clear()),
      /pause-broken/
    );
    assert.equal(existsSync(lock), true);
    await assert.rejects(
      vault.exclusive(async () => {}),
      (error) => error.code === "JIRA_AUTH_BUSY"
    );
    unlinkSync(lock);
  }
);

test(
  "AES-256-GCM vault rejects a foreign binding, wrong key, tampering and legacy blobs",
  { skip: !windows },
  (t) => {
    const root = privateRoot(t);
    const profile = { root, binding: BINDING, key: KEY };
    const vault = fileVault(profile, null, clock);
    vault.save(session("session-1"));
    vault.save(session("session-2"));
    const file = join(root, FILE);
    assert.equal(
      readdirSync(root).filter((name) => name.includes(".tmp")).length,
      0
    );
    assert.equal(statSync(file).size > 0, true);
    // A foreign binding derives a different key, and so does a wrong key.
    assert.throws(
      () =>
        fileVault(
          { root, binding: "c".repeat(64), key: KEY },
          null,
          clock
        ).load(),
      authRequired
    );
    assert.throws(
      () =>
        fileVault(
          { root, binding: BINDING, key: OTHER_KEY },
          null,
          clock
        ).load(),
      authRequired
    );
    // The key is mandatory: there is no unkeyed or OS-scoped fallback.
    assert.throws(
      () => fileVault({ root, binding: BINDING }, null, clock).load(),
      { code: "JIRA_AUTH_CONFIG" }
    );
    // Any bit flip in nonce, tag or ciphertext fails the GCM authentication.
    const intact = readFileSync(file);
    for (const offset of [8, 12, intact.length - 1]) {
      const tampered = Buffer.from(intact);
      tampered[offset] ^= 0xff;
      writeFileSync(file, tampered);
      assert.throws(() => vault.load(), authRequired);
    }
    // A legacy DPAPI blob is refused outright instead of being decoded.
    writeFileSync(
      file,
      Buffer.from("AQAAANCMnd8BFdERjHoAwE/Cl+sBAAAA", "base64")
    );
    assert.throws(() => vault.load(), authRequired);
  }
);

test(
  "AES-256-GCM vault backs one session manager without another login after restart",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const state = {
      pauses: 0,
      pause() {
        this.pauses++;
      },
    };
    let logins = 0;
    const manager = () =>
      createSessionManager({
        vault: fileVault({ root, binding: BINDING, key: KEY }, state, clock),
        epoch: () => BINDING,
        binding: BINDING,
        account: "fixture",
        provider: async () => {
          logins++;
          return { cookie: "JSESSIONID=synthetic-manager" };
        },
        verify: async () => true,
        now: clock,
        fetchImpl: async () => new Response(null, { status: 200 }),
      });
    assert.equal((await manager().login()).outcome, "authenticated");
    const read = t.mock.method(fs, "readFileSync", () => {
      throw Object.assign(new Error("locked"), { code: "EBUSY" });
    });
    syncBuiltinESMExports();
    try {
      await assert.rejects(manager().login({ reuse: true }), {
        code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
      });
      assert.equal(logins, 1);
    } finally {
      read.mock.restore();
      syncBuiltinESMExports();
    }
    assert.equal(logins, 1);
    const restarted = manager();
    assert.equal((await restarted.check()).outcome, "authenticated");
    assert.equal(logins, 1);
    assert.equal((await restarted.close()).outcome, "closed");
    assert.equal(state.pauses, 1);
    await assert.rejects(restarted.check(), authRequired);
  }
);
