import test from "node:test";
import assert from "node:assert/strict";
import { fork } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { once } from "node:events";
import {
  startBroker,
  brokerCall,
  callSync,
} from "../../scripts/t-jira-auth-broker.mjs";
import { ManagedAuthError } from "../../scripts/t-jira-auth-core.mjs";
import {
  AUTH_STATES,
  classifyLocalAuthError,
  inspectSessionFile,
  localBrokerState,
  localReadiness,
} from "../../scripts/t-jira-auth-local.mjs";
import {
  encodeSession,
  SESSION_FILE,
} from "../../scripts/t-jira-auth-storage.mjs";

const NOW = 1_700_000_000_000;
const BINDING = "b".repeat(64);
const sha256 = (value) => createHash("sha256").update(value).digest("hex");
const epochFor = (binding) => sha256(`t-jira-auth-file-epoch/1\0${binding}`);
const session = (overrides = {}) => ({
  id: "state-session",
  binding: BINDING,
  epoch: epochFor(BINDING),
  expiresAt: NOW + 3_600_000,
  cookie: "JSESSIONID=synthetic-state-secret",
  ...overrides,
});
function tempRoot(t, name = "jira-auth-state-") {
  const root = mkdtempSync(join(tmpdir(), name));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}
function writeSession(root, value, key) {
  writeFileSync(join(root, SESSION_FILE), encodeSession(value, key));
  writeFileSync(join(root, "session-valid-" + sha256(value.id)), "");
}
const snapshot = (root) =>
  Object.fromEntries(
    readdirSync(root)
      .sort()
      .map((name) => {
        const path = join(root, name);
        const stat = statSync(path);
        return [
          name,
          {
            size: stat.size,
            mtimeMs: stat.mtimeMs,
            bytes: stat.isFile() ? readFileSync(path).toString("base64") : null,
          },
        ];
      })
  );
const freePort = async () => {
  const probe = createServer().listen(0, "127.0.0.1");
  await once(probe, "listening");
  const { port } = probe.address();
  await new Promise((resolve) => probe.close(resolve));
  return port;
};
const recordFor = (id, clock, epoch = "worker-1") => ({
  id,
  binding: "profile",
  epoch,
  expiresAt: clock + 60000,
  cookie: "JSESSIONID=synthetic-broker-state",
});
async function brokerFixture(t, { standby = false, record = null } = {}) {
  const key = randomBytes(32);
  let clock = NOW;
  let epoch = "worker-1";
  const server = await startBroker({
    key,
    port: 0,
    record,
    standby,
    binding: "profile",
    epoch: () => epoch,
    now: () => clock,
    heartbeatMs: 60000,
  });
  t.after(() => server.close());
  return {
    key,
    server,
    get clock() {
      return clock;
    },
    restart: () => {
      epoch = "worker-2";
    },
    expire: () => {
      clock += 60001;
    },
    call: (request) => brokerCall({ key, port: server.port, request }),
  };
}

test("broker diagnose distinguishes READY, AUTH_EXPIRED and WORKER_EPOCH_CHANGED without mutating state", async (t) => {
  const f = await brokerFixture(t, {
    record: recordFor("first", NOW),
  });
  assert.deepEqual(await f.call({ action: "diagnose" }), {
    ok: true,
    state: "READY",
    standby: false,
    authenticated: true,
  });
  f.expire();
  const expired = {
    ok: true,
    state: "AUTH_EXPIRED",
    standby: false,
    authenticated: false,
  };
  assert.deepEqual(await f.call({ action: "diagnose" }), expired);
  // Diagnosis is read-only: the saved record is not evicted by either probe.
  assert.deepEqual(await f.call({ action: "diagnose" }), expired);
  assert.equal(f.server.server.listening, true);
  assert.deepEqual(await f.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });

  const changed = await brokerFixture(t, {
    record: recordFor("first", NOW),
  });
  changed.restart();
  assert.deepEqual(await changed.call({ action: "diagnose" }), {
    ok: true,
    state: "WORKER_EPOCH_CHANGED",
    standby: false,
    authenticated: false,
  });
  assert.equal(changed.server.server.listening, true);
  assert.deepEqual(await changed.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });
});

test("standby broker diagnose distinguishes empty, ready, expired and epoch states without stopping", async (t) => {
  const empty = await brokerFixture(t, { standby: true });
  assert.deepEqual(await empty.call({ action: "diagnose" }), {
    ok: true,
    state: "AUTH_INTERACTION_REQUIRED",
    standby: true,
    authenticated: false,
  });
  assert.equal(
    (
      await empty.call({
        action: "replace",
        record: recordFor("first", empty.clock),
      })
    ).ok,
    true
  );
  assert.deepEqual(await empty.call({ action: "diagnose" }), {
    ok: true,
    state: "READY",
    standby: true,
    authenticated: true,
  });
  empty.expire();
  assert.deepEqual(await empty.call({ action: "diagnose" }), {
    ok: true,
    state: "AUTH_EXPIRED",
    standby: true,
    authenticated: false,
  });
  assert.deepEqual(await empty.call({ action: "diagnose" }), {
    ok: true,
    state: "AUTH_EXPIRED",
    standby: true,
    authenticated: false,
  });
  assert.equal(empty.server.server.listening, true);

  const changed = await brokerFixture(t, { standby: true });
  changed.restart();
  assert.deepEqual(await changed.call({ action: "diagnose" }), {
    ok: true,
    state: "WORKER_EPOCH_CHANGED",
    standby: true,
    authenticated: false,
  });
  assert.equal(changed.server.server.listening, true);
});

test("a closed loopback port reports BROKER_NOT_RUNNING without starting a broker", async (t) => {
  const key = randomBytes(32);
  const port = await freePort();
  await assert.rejects(
    brokerCall({ key, port, request: { action: "diagnose" } }),
    (error) =>
      error.code === "JIRA_AUTH_REQUIRED" &&
      error.state === "BROKER_NOT_RUNNING"
  );
  assert.throws(
    () => callSync(key, port, { action: "diagnose" }),
    (error) =>
      error.code === "JIRA_AUTH_REQUIRED" &&
      error.state === "BROKER_NOT_RUNNING"
  );
  const profile = { key, c: { brokerPort: port } };
  const closed = {
    running: false,
    state: "BROKER_NOT_RUNNING",
    authenticated: false,
    standby: false,
  };
  assert.deepEqual(localBrokerState(profile), closed);
  // Probing never launches a broker; a second probe still sees the closed port.
  assert.deepEqual(localBrokerState(profile), closed);
});

test("readable session file inspection distinguishes READY, AUTH_EXPIRED, WORKER_EPOCH_CHANGED and AUTH_INTERACTION_REQUIRED read-only", (t) => {
  const key = randomBytes(32);
  const readyRoot = tempRoot(t);
  writeSession(readyRoot, session(), key);
  const readyProfile = {
    root: readyRoot,
    storeRoot: readyRoot,
    binding: BINDING,
    key,
  };
  const before = snapshot(readyRoot);
  assert.equal(inspectSessionFile(readyProfile, NOW), "READY");
  assert.deepEqual(snapshot(readyRoot), before);

  const expiredRoot = tempRoot(t);
  writeSession(expiredRoot, session({ expiresAt: NOW - 1 }), key);
  const expiredProfile = {
    root: expiredRoot,
    storeRoot: expiredRoot,
    binding: BINDING,
    key,
  };
  const expiredBefore = snapshot(expiredRoot);
  assert.equal(inspectSessionFile(expiredProfile, NOW), "AUTH_EXPIRED");
  assert.deepEqual(snapshot(expiredRoot), expiredBefore);

  const epochRoot = tempRoot(t);
  writeSession(epochRoot, session({ epoch: "foreign-epoch" }), key);
  const epochProfile = {
    root: epochRoot,
    storeRoot: epochRoot,
    binding: BINDING,
    key,
  };
  assert.equal(inspectSessionFile(epochProfile, NOW), "WORKER_EPOCH_CHANGED");

  const missingRoot = tempRoot(t);
  const missingBefore = snapshot(missingRoot);
  assert.equal(
    inspectSessionFile(
      { root: missingRoot, storeRoot: missingRoot, binding: BINDING, key },
      NOW
    ),
    "AUTH_INTERACTION_REQUIRED"
  );
  assert.deepEqual(snapshot(missingRoot), missingBefore);

  const tamperedRoot = tempRoot(t);
  writeSession(tamperedRoot, session(), key);
  const file = join(tamperedRoot, SESSION_FILE);
  const envelope = JSON.parse(readFileSync(file, "utf8"));
  envelope.record.cookie = "JSESSIONID=forged-state";
  writeFileSync(file, JSON.stringify(envelope));
  assert.equal(
    inspectSessionFile(
      { root: tamperedRoot, storeRoot: tamperedRoot, binding: BINDING, key },
      NOW
    ),
    "AUTH_INTERACTION_REQUIRED"
  );

  const ambiguousRoot = tempRoot(t);
  writeSession(ambiguousRoot, session(), key);
  writeFileSync(join(ambiguousRoot, "session-valid-" + "c".repeat(64)), "");
  assert.equal(
    inspectSessionFile(
      { root: ambiguousRoot, storeRoot: ambiguousRoot, binding: BINDING, key },
      NOW
    ),
    "AUTH_INTERACTION_REQUIRED"
  );
});

test("classifyLocalAuthError distinguishes all readiness failure states on synthetic fixtures", async (t) => {
  const key = randomBytes(32);
  const root = tempRoot(t);
  const profile = {
    root,
    storeRoot: root,
    binding: BINDING,
    key,
  };
  assert.equal(
    classifyLocalAuthError(new ManagedAuthError(), { profile, now: NOW }),
    "AUTH_INTERACTION_REQUIRED"
  );
  writeSession(root, session({ expiresAt: NOW - 1 }), key);
  assert.equal(
    classifyLocalAuthError(new ManagedAuthError(), { profile, now: NOW }),
    "AUTH_EXPIRED"
  );
  writeFileSync(join(root, "login.lock"), "");
  assert.equal(
    classifyLocalAuthError(new ManagedAuthError(), { profile, now: NOW }),
    "AUTH_BUSY"
  );
  assert.equal(
    classifyLocalAuthError(
      new ManagedAuthError("JIRA_AUTH_BUSY", "fixture busy"),
      { profile, now: NOW }
    ),
    "AUTH_BUSY"
  );
  assert.equal(
    classifyLocalAuthError(
      new ManagedAuthError("JIRA_AUTH_WORKER_CHANGED", "fixture epoch"),
      { profile, now: NOW }
    ),
    "WORKER_EPOCH_CHANGED"
  );
  for (const reason of ["request", "timeout"]) {
    assert.equal(
      classifyLocalAuthError(
        new ManagedAuthError("JIRA_AUTH_REQUIRED", "fixture proof", {
          stage: "proof",
          reason,
        }),
        { profile, now: NOW }
      ),
      "NETWORK_UNAVAILABLE"
    );
    assert.equal(
      classifyLocalAuthError(
        new ManagedAuthError("JIRA_AUTH_LOGIN_FAILED", "fixture login", {
          stage: "jira-callback",
          reason,
        }),
        { profile, now: NOW }
      ),
      "NETWORK_UNAVAILABLE"
    );
  }
  assert.equal(
    classifyLocalAuthError(
      new ManagedAuthError("JIRA_AUTH_REQUIRED", "fixture proof", {
        stage: "proof",
        reason: "verify",
      }),
      { profile, now: NOW }
    ),
    "AUTH_EXPIRED"
  );
  assert.equal(
    classifyLocalAuthError(
      new ManagedAuthError("JIRA_AUTH_PAUSED", "fixture paused"),
      { profile, now: NOW }
    ),
    "AUTH_INTERACTION_REQUIRED"
  );
  const port = await freePort();
  let brokerError;
  try {
    await brokerCall({
      key,
      port,
      request: { action: "diagnose" },
    });
  } catch (error) {
    brokerError = error;
  }
  assert.ok(brokerError);
  assert.equal(
    classifyLocalAuthError(brokerError, { profile, now: NOW }),
    "BROKER_NOT_RUNNING"
  );
  assert.ok(AUTH_STATES.includes("READY"));
});

test("auth-check readiness is READY while the broker is not running and leaves state unchanged", async (t) => {
  const key = randomBytes(32);
  const root = tempRoot(t);
  const port = await freePort();
  const profile = {
    root,
    storeRoot: root,
    binding: BINDING,
    key,
    c: { brokerPort: port },
  };
  writeSession(root, session(), key);
  const before = snapshot(root);
  assert.equal(inspectSessionFile(profile, NOW), "READY");
  assert.deepEqual(
    localReadiness(
      {
        ok: true,
        outcome: "authenticated",
        verified: true,
        expiresAt: NOW + 3_600_000,
      },
      profile
    ),
    {
      ok: true,
      outcome: "authenticated",
      verified: true,
      expiresAt: NOW + 3_600_000,
      state: "READY",
      ready: true,
      brokerState: "BROKER_NOT_RUNNING",
      brokerRunning: false,
    }
  );
  assert.deepEqual(snapshot(root), before);
});

function nextMessage(child, type, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      child.off("message", onMessage);
      child.off("exit", onExit);
      reject(new Error(`timeout waiting for ${type}`));
    }, timeoutMs);
    const onMessage = (message) => {
      if (message?.type !== type) return;
      clearTimeout(timer);
      child.off("message", onMessage);
      child.off("exit", onExit);
      resolve(message);
    };
    const onExit = (code) => {
      clearTimeout(timer);
      child.off("message", onMessage);
      reject(new Error(`child exited before ${type}: ${code}`));
    };
    child.on("message", onMessage);
    child.once("exit", onExit);
  });
}

test("concurrent agents get one interactive prompt and the competing agent is AUTH_BUSY", async (t) => {
  const dir = tempRoot(t, "jira-auth-lock-");
  const lockPath = join(dir, "login.lock");
  const promptFile = join(dir, "prompts.txt");
  const fixture = fileURLToPath(
    new URL("./fixtures/login-lock-agent.mjs", import.meta.url)
  );
  // Attach listeners before sending the start message.
  const first = fork(fixture, [], {
    stdio: ["ignore", "ignore", "ignore", "ipc"],
  });
  t.after(() => {
    if (first.exitCode === null && first.signalCode === null) first.kill();
  });
  const firstExit = new Promise((resolve) =>
    first.once("exit", (code) => resolve(code))
  );
  const firstPrompt = nextMessage(first, "prompt");
  first.send({ lockPath, promptFile, role: "first", hold: true });
  assert.deepEqual(await firstPrompt, { type: "prompt", role: "first" });
  assert.equal(readFileSync(promptFile, "utf8").trim(), "first");
  assert.equal(existsSync(lockPath), true);

  const second = fork(fixture, [], {
    stdio: ["ignore", "ignore", "ignore", "ipc"],
  });
  t.after(() => {
    if (second.exitCode === null && second.signalCode === null) second.kill();
  });
  const secondExit = new Promise((resolve) =>
    second.once("exit", (code) => resolve(code))
  );
  const secondError = nextMessage(second, "error");
  second.send({ lockPath, promptFile, role: "second", hold: true });
  assert.deepEqual(await secondError, {
    type: "error",
    role: "second",
    code: "JIRA_AUTH_BUSY",
    state: "AUTH_BUSY",
  });
  assert.equal(await secondExit, 1);
  // The competing agent produced no second prompt and did not delete the lock.
  assert.equal(readFileSync(promptFile, "utf8").trim(), "first");
  assert.equal(existsSync(lockPath), true);

  const firstDone = nextMessage(first, "done");
  first.send({ type: "release" });
  assert.deepEqual(await firstDone, { type: "done", role: "first" });
  assert.equal(await firstExit, 0);
  assert.equal(readFileSync(promptFile, "utf8").trim(), "first");
  assert.equal(existsSync(lockPath), false);
});

test("operator skill documents local Lenovo recovery and excludes remote or scheduled standby", () => {
  const skill = readFileSync(
    fileURLToPath(new URL("../../skills/t-jira/SKILL.md", import.meta.url)),
    "utf8"
  );
  const normalized = skill.replace(/\s+/g, " ");
  assert.ok(!skill.includes("Start-ScheduledTask"));
  assert.ok(!skill.includes("task-runner-jira-standby"));
  assert.ok(skill.includes("--broker-standby"));
  assert.ok(normalized.includes("Never start a standby broker from Dell"));
  assert.ok(normalized.includes("from the signed queue"));
  assert.ok(normalized.includes("from a worker job"));
  assert.ok(normalized.includes("through Task Scheduler"));
  assert.ok(normalized.includes("do not create a second broker"));
  assert.ok(normalized.includes("change the profile"));
  assert.ok(normalized.includes("pass login data through the queue"));
  assert.ok(normalized.includes("show this local step to the operator"));
  assert.ok(
    normalized.includes(
      "2FA code is entered only in the interactive Lenovo terminal"
    )
  );
  assert.ok(normalized.includes('`state: "READY"`'));
  assert.ok(normalized.includes('`brokerState: "BROKER_NOT_RUNNING"`'));
  for (const state of [
    "READY",
    "NETWORK_UNAVAILABLE",
    "BROKER_NOT_RUNNING",
    "WORKER_EPOCH_CHANGED",
    "AUTH_EXPIRED",
    "AUTH_BUSY",
    "AUTH_INTERACTION_REQUIRED",
  ])
    assert.ok(skill.includes(state), state);
});
