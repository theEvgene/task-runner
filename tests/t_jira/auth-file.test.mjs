import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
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
  "DPAPI vault keeps the saved session unchanged across a real process restart",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING }, null, clock);
    const saved = session("11111111-1111-4111-8111-111111111111");
    await vault.save(saved);
    assert.deepEqual(vault.load(), saved);
    const file = join(root, "session.dpapi");
    const raw = readFileSync(file);
    for (const secret of [
      "synthetic-restart-secret",
      "synthetic-atl-secret",
      saved.id,
    ])
      assert.equal(raw.includes(secret), false);
    // A second process can only read the session through DPAPI CurrentUser.
    const child = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "--eval",
        `import { fileVault } from ${JSON.stringify(MODULE)};
const [root, binding] = process.argv.slice(1);
process.stdout.write(JSON.stringify(fileVault({ root, binding }, null, () => ${NOW}).load()));`,
        root,
        BINDING,
      ],
      { encoding: "utf8" }
    );
    assert.equal(child.status, 0, child.stderr);
    assert.deepEqual(JSON.parse(child.stdout), saved);
    assert.equal(JSON.parse(child.stdout).epoch, BINDING);
  }
);

test(
  "stale invalidation cannot race a replacement login",
  { skip: !windows },
  async (t) => {
    const root = privateRoot(t);
    const profile = { root, binding: BINDING };
    const writer = fileVault(profile, null, clock);
    await writer.exclusive(() => writer.save(session("old")));
    let attempt;
    const reader = fileVault(profile, null, () => {
      // Interleave after decryption, before the stale reader can unlink.
      attempt = writer.exclusive(() => writer.save(session("new")));
      return NOW;
    });
    reader.invalidate("old");
    await assert.rejects(attempt, { code: "JIRA_AUTH_BUSY" });
    await writer.exclusive(() => writer.save(session("new")));
    writer.invalidate("old");
    assert.equal(writer.load().id, "new");
  }
);

test(
  "DPAPI vault keeps the login lock, conditional invalidate and close pause",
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
    const vault = fileVault({ root, binding: BINDING }, state, clock);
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
  "DPAPI vault rejects a foreign binding, tampering and leaves no temporary files",
  { skip: !windows },
  (t) => {
    const root = privateRoot(t);
    const vault = fileVault({ root, binding: BINDING }, null, clock);
    vault.save(session("session-1"));
    vault.save(session("session-2"));
    const file = join(root, "session.dpapi");
    assert.equal(
      readdirSync(root).filter((name) => name.includes(".tmp")).length,
      0
    );
    assert.equal(statSync(file).size > 0, true);
    assert.throws(
      () => fileVault({ root, binding: "c".repeat(64) }, null, clock).load(),
      authRequired
    );
    writeFileSync(file, "not-a-dpapi-blob");
    assert.throws(() => vault.load(), authRequired);
  }
);

test(
  "DPAPI vault backs one session manager without another login after restart",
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
        vault: fileVault({ root, binding: BINDING }, state, clock),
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
    assert.equal(logins, 1);
    const restarted = manager();
    assert.equal((await restarted.check()).outcome, "authenticated");
    assert.equal(logins, 1);
    assert.equal((await restarted.close()).outcome, "closed");
    assert.equal(state.pauses, 1);
    await assert.rejects(restarted.check(), authRequired);
  }
);
