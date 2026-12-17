import childProcess from "node:child_process";
import {
  durableEpoch,
  localPreflight,
} from "../../scripts/t-jira-auth-local.mjs";
import { syncBuiltinESMExports } from "node:module";
import { runProvider } from "../../scripts/t-jira-auth-provider.mjs";
import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import {
  MAX_INFRA_RETRIES,
  createLoginGuard,
  otpState,
} from "../../scripts/t-jira-auth-otp.mjs";
import { managedTransport } from "../../scripts/t-jira-auth-auto.mjs";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";
import {
  ManagedAuthError,
  createSessionManager,
} from "../../scripts/t-jira-auth-core.mjs";

const binding = "a".repeat(64);
const read = { path: "/rest/api/2/myself" };
const code = (expected) => (error) =>
  error instanceof ManagedAuthError && error.code === expected;

// Synthetic local state and session only. No broker, browser or live Jira.
function harness(t) {
  const dir = mkdtempSync(join(tmpdir(), "jira-auth-infra-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const statePath = join(dir, "otp-state.json");
  const lockPath = join(dir, "login.lock");
  let saved = null,
    epoch = "worker-1",
    now = 100000,
    providerMode = "ok",
    verifyOk = true,
    failSave = false,
    gate = null,
    proofFetch = null,
    providers = 0,
    verifies = 0,
    saves = 0;
  const state = () =>
    otpState(
      statePath,
      binding,
      () => {},
      () => now
    );
  const manager = (automatic = true) => {
    const current = state();
    const guard = createLoginGuard(lockPath, current);
    const result = createSessionManager({
      vault: {
        load: () => saved,
        save: (value) => {
          saves++;
          if (failSave === "offline") {
            assert.equal(JSON.parse(readFileSync(statePath)).paused, false);
            throw new ManagedAuthError(
              "JIRA_AUTH_LOCAL_UNAVAILABLE",
              "offline"
            );
          }
          if (failSave)
            throw new ManagedAuthError(
              "JIRA_AUTH_LOCAL_UNAVAILABLE",
              "fixture save unavailable"
            );
          saved = value;
          if (providerMode === "rotate-save") epoch = "worker-2";
        },
        invalidate: (id) => {
          if (providerMode === "deny-revoke") throw Error("offline");
          if (saved?.id === id) saved = null;
        },
        clear: () =>
          guard.clear(() => {
            saved = null;
          }),
        exclusive: guard.exclusive,
        beginLogin: (reuse) => current.begin(reuse),
        finishLogin: () => current.enable(),
      },
      epoch: () => binding,
      generation: () => {
        if (providerMode === "rotated")
          throw new ManagedAuthError("JIRA_AUTH_CONFIG", "PID changed");
        if (providerMode === "helper-down")
          return durableEpoch({ binding }, () =>
            readFileSync(join(dir, "worker.pid"))
          );
        return epoch;
      },
      binding,
      account: "fixture",
      now: () => now,
      provider: async () => {
        providers++;
        if (providerMode === "missing-file")
          localPreflight(() => readFileSync(join(dir, "provider.mjs")));
        if (providerMode === "blocked") await gate;
        if (providerMode === "startup")
          throw new ManagedAuthError(
            "JIRA_AUTH_LOGIN_FAILED",
            "fixture provider startup",
            { stage: "provider-startup", reason: "config" }
          );
        if (providerMode && typeof providerMode === "object")
          throw new ManagedAuthError(
            "JIRA_AUTH_LOGIN_FAILED",
            "fixture provider refusal",
            {
              stage: "idhub-password",
              reason: providerMode.reason,
              status: providerMode.status,
            }
          );
        if (providerMode === "credential")
          throw Error("fixture credential detail");
        if (providerMode === "network")
          throw new ManagedAuthError(
            "JIRA_AUTH_LOGIN_FAILED",
            "fixture provider network",
            { stage: "jira-callback", reason: "request" }
          );
        if (providerMode === "timeout")
          throw new ManagedAuthError(
            "JIRA_AUTH_LOGIN_FAILED",
            "fixture provider timeout",
            { stage: "jira-callback", reason: "timeout" }
          );
        if (providerMode === "epoch") epoch = "worker-2";
        return { cookie: "fixture=synthetic" };
      },
      verify: async (options) => {
        if (providerMode === "close-check") await manager().close();
        if (providerMode === "deny-revoke")
          await options.fetchImpl(options.origin, {});
        if (proofFetch) {
          const { payload } = await new JiraTransport({
            ...options,
            fetchImpl: proofFetch,
          }).request({ path: "/rest/api/2/myself" });
          verifies++;
          return payload?.active === true;
        }
        verifies++;
        if (providerMode === "rotate-proof") providerMode = "rotated";
        if (providerMode === "fail-after-proof") providerMode = "helper-down";
        return verifyOk;
      },
      fetchImpl: async () =>
        new Response(JSON.stringify({ active: true }), {
          status: providerMode === "deny-revoke" ? 401 : 200,
        }),
    });
    return { ...result, automatic };
  };
  return {
    manager,
    state: () => JSON.parse(readFileSync(statePath, "utf8")),
    rewriteState: (value) =>
      writeFileSync(statePath, JSON.stringify(value), "utf8"),
    providers: () => providers,
    verifies: () => verifies,
    saves: () => saves,
    mode: (value) => {
      providerMode = value;
    },
    proofFetch: (value) => {
      proofFetch = value;
    },
    denyVerify: () => {
      verifyOk = false;
    },
    failSave: (value) => {
      failSave = value;
    },
    advance: (ms) => {
      now += ms;
    },
    expire: () => {
      now += 9 * 3600000;
    },
    block: () => {
      let release;
      gate = new Promise((resolve) => {
        release = resolve;
      });
      providerMode = "blocked";
      return () => release();
    },
  };
}

async function activate(t) {
  const h = harness(t);
  await h.manager().login();
  assert.equal(h.state().paused, false);
  h.expire();
  return h;
}

test("renewal is restored before a profile outage during save", async (t) => {
  const h = await activate(t);
  h.failSave("offline");
  await assert.rejects(
    h.manager().login({ reuse: true }),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  h.failSave(false);
  assert.equal((await h.manager().login({ reuse: true })).verified, true);
});

test("check reports storage failure when revoking a denied session", async (t) => {
  const h = harness(t);
  await h.manager(false).login();
  h.mode("deny-revoke");
  await assert.rejects(
    h.manager().check(),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
});

for (const [mode, expected] of [
  ["rotate-proof", "JIRA_AUTH_CONFIG"],
  ["rotate-save", "JIRA_AUTH_WORKER_CHANGED"],
])
  test(
    mode + " rejects in-flight login and permits later renewal",
    async (t) => {
      const h = await activate(t);
      h.mode(mode);
      await assert.rejects(h.manager().login({ reuse: true }), code(expected));
      h.mode("ok");
      assert.throws(() => h.manager().options(), code("JIRA_AUTH_REQUIRED"));
      assert.equal((await h.manager().login({ reuse: true })).verified, true);
    }
  );

test("check cannot confirm a session closed during proof", async (t) => {
  const h = harness(t);
  await h.manager(false).login();
  h.mode("close-check");
  await assert.rejects(h.manager().check(), code("JIRA_AUTH_REQUIRED"));
});

for (const [mode, reason] of [
  ["network", "request"],
  ["timeout", "timeout"],
])
  test(`provider ${reason} failure restores renewal and allows a later login`, async (t) => {
    const h = await activate(t);
    h.mode(mode);
    await assert.rejects(
      managedTransport(h.manager(), true),
      (error) =>
        code("JIRA_AUTH_LOGIN_FAILED")(error) && error.reason === reason
    );
    assert.equal(h.state().paused, false);
    h.mode("ok");
    const transport = await managedTransport(h.manager(), true);
    assert.equal((await transport.request(read)).payload.active, true);
    assert.equal(h.state().paused, false);
    assert.equal(h.state().infraFailures, undefined);
  });

for (const [fetchImpl, reason] of [
  [
    async () => {
      throw Object.assign(new Error("fixture proof timeout"), {
        name: "TimeoutError",
      });
    },
    "timeout",
  ],
  [
    async () => {
      throw new TypeError("fetch failed");
    },
    "request",
  ],
])
  test(`proof ${reason} failure restores renewal and allows a later login`, async (t) => {
    const h = await activate(t);
    h.proofFetch(fetchImpl);
    await assert.rejects(
      managedTransport(h.manager(), true),
      (error) =>
        code("JIRA_AUTH_REQUIRED")(error) &&
        error.stage === "proof" &&
        error.reason === reason
    );
    assert.equal(h.state().paused, false);
    h.proofFetch(null);
    const transport = await managedTransport(h.manager(), true);
    assert.equal((await transport.request(read)).payload.active, true);
    assert.equal(h.state().paused, false);
    assert.equal(h.state().infraFailures, undefined);
  });

for (const [name, fetchImpl] of [
  [
    "HTTP 403 with unreadable body",
    async () => {
      const response = new Response(null, { status: 403 });
      Object.defineProperty(response, "text", {
        value: async () => {
          throw new TypeError("fixture body read failure");
        },
      });
      return response;
    },
  ],
  [
    "HTTP 200 HTML login page",
    async () =>
      new Response("<!doctype html><html><body>login</body></html>", {
        status: 200,
        headers: { "content-type": "text/html" },
      }),
  ],
  [
    "HTTP 302 with malformed Location",
    async () =>
      new Response(null, { status: 302, headers: { location: "http://[" } }),
  ],
  [
    "HTTP 302 with credentials in Location",
    async (url) => {
      const target = new URL("/path", url);
      target.username = "fixture";
      return new Response(null, {
        status: 302,
        headers: { location: target.href },
      });
    },
  ],
  [
    "HTTP 302 with blob: Location",
    async (url) =>
      new Response(null, {
        status: 302,
        headers: { location: `blob:${new URL(url).origin}/fixture` },
      }),
  ],
  [
    "HTTP 302 without Location and unreadable body",
    async () => {
      const response = new Response(null, { status: 302 });
      Object.defineProperty(response, "text", {
        value: async () => {
          throw new TypeError("fixture body read failure");
        },
      });
      return response;
    },
  ],
  ["HTTP 401", async () => new Response(null, { status: 401 })],
  ["HTTP 403", async () => new Response(null, { status: 403 })],
])
  test(`proof ${name} keeps the durable pause`, async (t) => {
    const h = await activate(t);
    let fetchCalls = 0;
    h.proofFetch(async (...args) => {
      fetchCalls++;
      return fetchImpl(...args);
    });
    await assert.rejects(
      managedTransport(h.manager(), true),
      (error) =>
        code("JIRA_AUTH_REQUIRED")(error) &&
        error.stage === "proof" &&
        error.reason === "verify"
    );
    assert.equal(fetchCalls, 1);
    assert.equal(h.state().paused, true);
    const calls = h.providers();
    await assert.rejects(
      managedTransport(h.manager(), true),
      code("JIRA_AUTH_PAUSED")
    );
    assert.equal(h.providers(), calls);
  });

for (const status of [401, 403])
  for (const reason of ["request", "timeout"])
    test(`provider HTTP ${status} with reason ${reason} keeps the durable pause`, async (t) => {
      const h = await activate(t);
      h.mode({ status, reason });
      await assert.rejects(
        managedTransport(h.manager(), true),
        (error) =>
          code("JIRA_AUTH_LOGIN_FAILED")(error) &&
          error.status === status &&
          error.reason === reason
      );
      assert.equal(h.state().paused, true);
      const calls = h.providers();
      await assert.rejects(
        managedTransport(h.manager(), true),
        code("JIRA_AUTH_PAUSED")
      );
      assert.equal(h.providers(), calls);
    });

test("missing lock directory is a storage error, not contention", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "jira-lock-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const guard = createLoginGuard(join(dir, "absent", "login.lock"));
  await assert.rejects(
    guard.exclusive(() => {}),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
});

test("provider fork failure preserves a safe startup diagnostic", async (t) => {
  const fork = t.mock.method(childProcess, "fork", () => {
    throw Object.assign(new Error("fixture"), { code: "EAGAIN" });
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(
      runProvider({}, () => {}),
      {
        code: "JIRA_AUTH_LOGIN_FAILED",
        stage: "provider-startup",
        reason: "startup",
      }
    );
  } finally {
    fork.mock.restore();
    syncBuiltinESMExports();
  }
});

test("prelaunch file outage allows renewal after recovery", async (t) => {
  const h = await activate(t);
  h.mode("missing-file");
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_LOGIN_FAILED")
  );
  assert.equal(h.state().paused, false);
  h.mode("ok");
  await managedTransport(h.manager(), true);
  assert.equal(h.state().infraFailures, undefined);
});

test("provider startup failure restores enabled renewal for the next command", async (t) => {
  const h = await activate(t);
  h.mode("startup");
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_LOGIN_FAILED")
  );
  assert.deepEqual(
    {
      paused: h.state().paused,
      infraFailures: h.state().infraFailures,
    },
    { paused: false, infraFailures: 1 }
  );
  h.mode("ok");
  const transport = await managedTransport(h.manager(), true);
  assert.equal((await transport.request(read)).payload.active, true);
  assert.equal(h.state().paused, false);
  assert.equal(h.state().infraFailures, undefined);
  assert.equal(h.providers(), 3);
});

test("session save failure after successful verification restores renewal", async (t) => {
  const h = await activate(t);
  const verified = h.verifies();
  const saved = h.saves();
  h.failSave(true);
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.equal(h.verifies(), verified + 1);
  assert.equal(h.saves(), saved + 1);
  assert.deepEqual(
    {
      paused: h.state().paused,
      infraFailures: h.state().infraFailures,
    },
    { paused: false, infraFailures: 1 }
  );
  h.failSave(false);
  const transport = await managedTransport(h.manager(), true);
  assert.equal((await transport.request(read)).payload.active, true);
  assert.equal(h.state().paused, false);
  assert.equal(h.state().infraFailures, undefined);
});

test("worker validation outage after proof permits later renewal", async (t) => {
  const h = await activate(t);
  h.mode("fail-after-proof");
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.equal(h.state().paused, false);
  h.mode("ok");
  await managedTransport(h.manager(), true);
  assert.equal(h.state().infraFailures, undefined);
});

test("worker epoch change during login restores enabled renewal", async (t) => {
  const h = await activate(t);
  h.mode("epoch");
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_WORKER_CHANGED")
  );
  assert.deepEqual(
    {
      paused: h.state().paused,
      infraFailures: h.state().infraFailures,
    },
    { paused: false, infraFailures: 1 }
  );
  h.mode("ok");
  const transport = await managedTransport(h.manager(), true);
  assert.equal((await transport.request(read)).payload.active, true);
});

test("failed credential attempt keeps the durable pause", async (t) => {
  const h = await activate(t);
  h.mode("credential");
  await assert.rejects(
    managedTransport(h.manager(), true),
    (error) =>
      code("JIRA_AUTH_LOGIN_FAILED")(error) &&
      !error.message.includes("credential detail")
  );
  assert.deepEqual(
    { paused: h.state().paused, infraFailures: h.state().infraFailures },
    { paused: true, infraFailures: 1 }
  );
  const calls = h.providers();
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(h.providers(), calls);
});

test("failed account proof keeps the durable pause", async (t) => {
  const h = await activate(t);
  h.denyVerify();
  await assert.rejects(
    managedTransport(h.manager(), true),
    (error) =>
      code("JIRA_AUTH_REQUIRED")(error) &&
      error.stage === "proof" &&
      error.reason === "verify"
  );
  assert.deepEqual(
    { paused: h.state().paused, infraFailures: h.state().infraFailures },
    { paused: true, infraFailures: 1 }
  );
  const calls = h.providers();
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(h.providers(), calls);
});

test("binding mismatch and explicit close still pause", async (t) => {
  const h = await activate(t);
  h.rewriteState({ ...h.state(), binding: "b".repeat(64) });
  const calls = h.providers();
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(h.providers(), calls);

  const other = await activate(t);
  await other.manager().close();
  assert.equal(other.state().paused, true);
  await assert.rejects(
    managedTransport(other.manager(), true),
    code("JIRA_AUTH_PAUSED")
  );
});

test("repeated infrastructure failures throttle renewal for five minutes", async (t) => {
  const h = await activate(t);
  h.mode("startup");
  for (let attempt = 1; attempt <= MAX_INFRA_RETRIES; attempt++) {
    await assert.rejects(
      managedTransport(h.manager(), true),
      code("JIRA_AUTH_LOGIN_FAILED")
    );
    assert.equal(h.state().infraFailures, attempt);
    assert.equal(h.state().paused, false);
  }
  const calls = h.providers();
  h.mode("ok");
  h.advance(299999);
  await assert.rejects(
    managedTransport(h.manager(), true),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.equal(h.providers(), calls);
  h.advance(1);
  await managedTransport(h.manager(), true);
  assert.equal(h.providers(), calls + 1);
  assert.equal(h.state().infraFailures, undefined);
  assert.equal(h.state().retryAt, undefined);
});

test("an infrastructure failure restores renewal only under the login lock", async (t) => {
  const h = await activate(t);
  const release = h.block();
  const first = h.manager().login({ reuse: true });
  await new Promise((resolve) => setImmediate(resolve));
  await assert.rejects(h.manager().login(), code("JIRA_AUTH_BUSY"));
  release();
  assert.equal((await first).verified, true);
  assert.equal(h.state().paused, false);
  assert.equal(h.state().infraFailures, undefined);
});
