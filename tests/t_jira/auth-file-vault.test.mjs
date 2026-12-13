import test from "node:test";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import assert from "node:assert/strict";
import {
  checkProfileInput,
  checkSessionIsolation,
  clearBoth,
  decodeEnrollment,
  localPreflight,
  durableEpoch,
} from "../../scripts/t-jira-auth-local.mjs";

test("malformed enrollment bytes fail as config during preflight", () => {
  assert.throws(
    () => localPreflight(() => decodeEnrollment(Buffer.from([255]))),
    { code: "JIRA_AUTH_CONFIG" }
  );
  assert.equal(decodeEnrollment(Buffer.from("fixture\r\n")), "fixture");
});

test("profile inputs cannot overlap managed files", () => {
  for (const name of [
    "SESSION.aesgcm",
    "session.aesgcm.",
    "SESSION.txt",
    "session.txt.",
    "session-valid-" + "a".repeat(64),
    "login.lock",
    "otp-state.json",
    "legacy-pause.json",
  ])
    assert.throws(() => checkProfileInput(name), { code: "JIRA_AUTH_CONFIG" });
  checkProfileInput("otp.uri");
});

test("upgrade close clears legacy state even on file failure and propagates errors", async () => {
  const calls = [];
  const legacy = { clear: () => calls.push("legacy") };
  await clearBoth(() => calls.push("file"), legacy);
  await assert.rejects(
    clearBoth(() => Promise.reject(Error("file")), legacy),
    /file/
  );
  await assert.rejects(
    clearBoth(() => calls.push("file"), {
      clear: () => Promise.reject(Error("broker")),
    }),
    /broker/
  );
  assert.deepEqual(calls, ["file", "legacy", "legacy", "file"]);
});

const profile = {
  binding: "a".repeat(64),
};

test("the saved epoch is stable across a worker restart while validation still runs", () => {
  let validations = 0;
  let pid = 100;
  const validate = () => {
    validations += 1;
    pid += 1; // every call simulates a restarted worker identity
    return `worker-${pid}`;
  };
  const first = durableEpoch(profile, validate);
  const second = durableEpoch(profile, validate);
  assert.equal(first, second);
  assert.equal(validations, 2);
  assert.match(first, /^[0-9a-f]{64}$/);
});

test("a changed profile binding changes the saved epoch and a failed validation refuses", () => {
  const other = { ...profile, binding: "b".repeat(64) };
  assert.notEqual(
    durableEpoch(profile, () => "worker"),
    durableEpoch(other, () => "worker")
  );
  assert.throws(() =>
    durableEpoch(profile, () => {
      throw new Error("worker invalid");
    })
  );
  assert.throws(() =>
    durableEpoch({ binding: "not-a-digest" }, () => "worker")
  );
});
import { fileVault } from "../../scripts/t-jira-auth-file.mjs";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  writeFileSync,
  rmSync,
} from "node:fs";
import { join } from "node:path";
const windows = process.platform === "win32";
const NOW = 1_700_000_000_000;
const BINDING = "b".repeat(64);
const KEY = Buffer.alloc(32, 0x5a);

const FILE = "session.txt";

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
  "offline close without a session directory is idempotent",
  { skip: !windows },
  async (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-empty-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const profile = { root, binding: BINDING, key: KEY };
    fileVault(profile, null, clock);
    const cleanupRoot = join(root, "absent");
    const offline = fileVault(
      {
        ...profile,
        cleanupRoot,
        sessionDirectory() {
          throw Error("offline");
        },
      },
      null,
      clock
    );
    await offline.exclusive(() => offline.clear());
    assert.equal(existsSync(cleanupRoot), false);
  }
);
test(
  "offline worker storage permits cleanup only",
  { skip: !windows },
  async (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-clean-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const profile = { root, binding: BINDING, key: KEY };
    fileVault(profile, null, clock).save(session());
    const offline = fileVault(
      {
        ...profile,
        cleanupRoot: root,
        sessionDirectory() {
          throw Error("offline");
        },
      },
      null,
      clock
    );
    await offline.exclusive(() => offline.clear());
    assert.equal(existsSync(join(root, FILE)), false);
    assert.throws(() => offline.preflight(), { code: "JIRA_AUTH_CONFIG" });
  }
);
test("Documents session directory must be disjoint from worker paths", () => {
  const store = join("Documents", "performance", "task-runner", "jira-auth");
  for (const other of [
    store,
    join("Documents", "performance"),
    join(store, "queue"),
  ])
    assert.throws(() => checkSessionIsolation(store, other), {
      code: "JIRA_AUTH_CONFIG",
    });
  checkSessionIsolation(store, join("Documents", "worker"));
});
test(
  "late invalidation during permit pruning is idempotent",
  { skip: !windows },
  (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-prune-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const store = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    store.save(session("first"));
    const remove = fs.unlinkSync;
    let raced = false;
    const hook = t.mock.method(fs, "unlinkSync", (path) => {
      if (!raced && path.includes("session-valid-")) {
        raced = true;
        store.invalidate("first");
      }
      return remove(path);
    });
    syncBuiltinESMExports();
    try {
      store.save(session("next"));
    } finally {
      hook.mock.restore();
      syncBuiltinESMExports();
    }
    assert.equal(raced, true);
    assert.equal(store.load().id, "next");
  }
);
test(
  "generation changes during final readback abort replacement",
  { skip: !windows },
  (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-generation-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const store = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    store.save(session("first"));
    let checks = 0;
    assert.throws(() =>
      store.save(session("replacement"), () => {
        if (++checks === 2) throw Error("changed");
      })
    );
    assert.equal(checks, 2);
    assert.equal(store.load().id, "first");
  }
);
test(
  "ambiguous permits after an interruption cannot revive a restored session",
  { skip: !windows },
  (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-permit-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const store = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    store.save(session());
    writeFileSync(join(root, "session-valid-" + "c".repeat(64)), "");
    assert.throws(() => store.load(), { code: "JIRA_AUTH_REQUIRED" });
  }
);
test(
  "close revokes the profile even when Documents cannot open",
  { skip: !windows },
  async (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-revoke-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const profile = { root, binding: BINDING, key: KEY };
    const active = fileVault(profile, null, clock);
    active.save(session());
    let paused = false;
    const offline = fileVault(
      {
        ...profile,
        sessionDirectory() {
          throw Error("offline");
        },
      },
      {
        pause() {
          paused = true;
        },
      },
      clock
    );
    assert.throws(() => offline.preflight(), { code: "JIRA_AUTH_CONFIG" });
    await assert.rejects(
      offline.exclusive(() => offline.clear()),
      { code: "JIRA_AUTH_CONFIG" }
    );
    assert.equal(paused, true);
    assert.throws(() => active.load(), { code: "JIRA_AUTH_REQUIRED" });
  }
);
test(
  "close clears interrupted writes and a new checkout blocks save",
  { skip: !windows },
  async (t) => {
    const root = mkdtempSync(join(process.env.LOCALAPPDATA, "txt-close-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const vault = fileVault({ root, binding: BINDING, key: KEY }, null, clock);
    const tmp = join(root, FILE + ".12345678-1234-4123-a123-123456789abc.tmp");
    writeFileSync(tmp, "fixture");
    const old = join(root, "session.aesgcm");
    writeFileSync(old, "TJAF2/1\nfixture");
    await vault.exclusive(() => vault.clear());
    assert.equal(existsSync(tmp), false);
    assert.equal(existsSync(old), false);
    mkdirSync(join(root, ".git"));
    assert.throws(() => vault.save(session()), { code: "JIRA_AUTH_CONFIG" });
  }
);
