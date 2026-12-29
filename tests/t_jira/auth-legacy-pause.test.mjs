import { runManagedProvider } from "../../scripts/t-jira-auth-provider.mjs";
import test from "node:test";
import assert from "node:assert/strict";
import {
  existsSync,
  symlinkSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import {
  claimLegacyPause,
  createLoginGuard,
  wireRecovery,
  recoverySnapshot,
  directRecoveryFile,
  otpState,
} from "../../scripts/t-jira-auth-otp.mjs";
import { legacySessionCheck } from "../../scripts/t-jira-auth-local.mjs";
import {
  ManagedAuthError,
  createSessionManager,
} from "../../scripts/t-jira-auth-core.mjs";
import { JiraTransport } from "../../scripts/jira_protocol/protocol.mjs";

// Synthetic profile facts and state only. No real enrollment, code or cookie.
const BINDING = "b".repeat(64);
const FOREIGN = "c".repeat(64);
const NOW = 100000;
const CLAIM = "legacy-pause.json";
const code = (expected) => (error) =>
  error instanceof ManagedAuthError && error.code === expected;

// The state file shape a revision before the single-use claim produced. It is
// the only shape that may qualify, and only with a matching binding, a pause
// and a positive lastIssuedAt.
const legacyState = (extra = {}) => ({
  binding: BINDING,
  lastIssuedAt: 60000,
  paused: true,
  ...extra,
});

function sandbox(t) {
  const dir = mkdtempSync(join(tmpdir(), "jira-legacy-pause-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const statePath = join(dir, "otp-state.json");
  const claimPath = join(dir, CLAIM);
  return {
    dir,
    statePath,
    claimPath,
    lockPath: join(dir, "login.lock"),
    state: (binding = BINDING, checkPrivate = () => {}) =>
      otpState(statePath, binding, checkPrivate, () => NOW),
    write: (value) =>
      writeFileSync(
        statePath,
        typeof value === "string" ? value : JSON.stringify(value)
      ),
  };
}

test("a matching legacy pause is claimed once and never again", (t) => {
  const s = sandbox(t);
  s.write(legacyState());
  s.state().claimLegacyPause();
  const claim = JSON.parse(readFileSync(s.claimPath, "utf8"));
  assert.deepEqual(Object.keys(claim).sort(), ["claimedAt", "schema"]);
  assert.equal(claim.schema, "t-jira-auth-legacy-pause/1");
  assert.equal(claim.claimedAt, NOW);
  // No credential, profile input or binding digest is written to the claim.
  const text = readFileSync(s.claimPath, "utf8");
  assert.ok(!text.includes(BINDING));
  assert.throws(() => s.state().claimLegacyPause(), code("JIRA_AUTH_PAUSED"));
  // The state file itself is untouched by a refused replay.
  assert.deepEqual(
    JSON.parse(readFileSync(s.statePath, "utf8")),
    legacyState()
  );
});

test("missing, corrupt, changed, uninitialized and enabled profiles are refused", (t) => {
  const missing = sandbox(t);
  assert.throws(
    () => missing.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(existsSync(missing.claimPath), false);

  const corrupt = sandbox(t);
  corrupt.write("{not json");
  assert.throws(
    () => corrupt.state().claimLegacyPause(),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.equal(existsSync(corrupt.claimPath), false);

  const changed = sandbox(t);
  changed.write(legacyState({ binding: FOREIGN }));
  assert.throws(
    () => changed.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(existsSync(changed.claimPath), false);

  for (const lastIssuedAt of [-1, 0]) {
    const uninitialized = sandbox(t);
    uninitialized.write(legacyState({ lastIssuedAt }));
    assert.throws(
      () => uninitialized.state().claimLegacyPause(),
      code("JIRA_AUTH_PAUSED")
    );
    assert.equal(existsSync(uninitialized.claimPath), false);
  }

  const enabled = sandbox(t);
  enabled.write(legacyState({ paused: false }));
  assert.throws(
    () => enabled.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(existsSync(enabled.claimPath), false);
});

test("a corrupt claim record fails closed instead of re-authorizing", (t) => {
  const s = sandbox(t);
  s.write(legacyState());
  writeFileSync(s.claimPath, "{corrupt");
  assert.throws(
    () => s.state().claimLegacyPause(),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
});

test("a new pause is claimed before it is written, even when its write fails", (t) => {
  for (const [name, act] of [
    ["begin", (state) => state.begin(false)],
    ["close", (state) => state.pause()],
  ]) {
    const s = sandbox(t);
    s.write(legacyState());
    const failing = s.state(BINDING, (candidate) => {
      if (String(candidate).endsWith(".tmp"))
        throw Error("fixture pause write failure");
    });
    assert.throws(
      () => act(failing),
      code("JIRA_AUTH_LOCAL_UNAVAILABLE"),
      name
    );
    // The claim is durable first, so the failed pause write can never leave a
    // pause that still qualifies as a legacy pause.
    assert.equal(existsSync(s.claimPath), true, name);
    assert.throws(
      () => s.state().claimLegacyPause(),
      code("JIRA_AUTH_PAUSED"),
      name
    );
    assert.deepEqual(
      JSON.parse(readFileSync(s.statePath, "utf8")),
      legacyState()
    );
  }
});

test("an unclaimed pause written before a claim failure cannot be claimed", (t) => {
  const s = sandbox(t);
  s.write(legacyState());
  // A claim path that cannot be created is a local fault, not a silent pass.
  mkdirSync(s.claimPath);
  assert.throws(
    () => s.state().begin(false),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  // No new pause was persisted, so the original state is still the only pause.
  assert.deepEqual(
    JSON.parse(readFileSync(s.statePath, "utf8")),
    legacyState()
  );
  assert.throws(
    () => s.state().claimLegacyPause(),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
});

test("an existing claim is re-validated: a valid one is reused, corruption refuses", (t) => {
  const s = sandbox(t);
  s.write(legacyState());
  writeFileSync(
    s.claimPath,
    JSON.stringify({ schema: "t-jira-auth-legacy-pause/1", claimedAt: 1 })
  );
  s.state().begin(false);
  assert.equal(JSON.parse(readFileSync(s.statePath, "utf8")).paused, true);

  const corrupt = sandbox(t);
  corrupt.write(legacyState());
  writeFileSync(corrupt.claimPath, JSON.stringify({ schema: "wrong" }));
  assert.throws(
    () => corrupt.state().begin(false),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.deepEqual(
    JSON.parse(readFileSync(corrupt.statePath, "utf8")),
    legacyState()
  );
});

test("a new pause from an attempt, an explicit close or a failed login is ineligible", (t) => {
  const attempt = sandbox(t);
  attempt.write(legacyState());
  attempt.state().begin(false);
  assert.throws(
    () => attempt.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );

  const closed = sandbox(t);
  closed.write(legacyState());
  closed.state().pause();
  assert.equal(JSON.parse(readFileSync(closed.statePath, "utf8")).paused, true);
  assert.throws(
    () => closed.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );

  const failed = sandbox(t);
  failed.write(legacyState());
  failed.state().begin(false);
  // A failed attempt keeps the pause but never restores legacy eligibility.
  assert.throws(
    () => failed.state().claimLegacyPause(),
    code("JIRA_AUTH_PAUSED")
  );
});

// One managed-session fixture with the real OTP state and claim file, an
// in-memory session and staging for both local stores, plus a synthetic
// provider that counts its calls.
function sessionFixture(t, { challenge = true } = {}) {
  const s = sandbox(t);
  let saves = 0,
    saved = null,
    legacySaved = null,
    logins = 0,
    failLogin = false,
    failLegacy = false;
  const create = () => {
    const otp = s.state();
    const guard = createLoginGuard(s.lockPath, otp);
    const manager = createSessionManager({
      vault: {
        load: () => saved,
        save: (value) => {
          saves++;
          saved = value;
        },
        invalidate: () => {
          saved = null;
        },
        clear: () =>
          guard.clear(() => {
            saved = null;
          }),
        exclusive: guard.exclusive,
        claimActivation: () => otp.claimActivation(),
        beginLogin: (reuse) => otp.begin(reuse),
        finishLogin: () => otp.enable(),
        claimLegacyPause: () =>
          claimLegacyPause(
            legacySessionCheck(
              { load: () => saved },
              {
                load: () => {
                  if (failLegacy)
                    throw new ManagedAuthError(
                      "JIRA_AUTH_LOCAL_UNAVAILABLE",
                      "fixture legacy broker unavailable"
                    );
                  return legacySaved;
                },
              }
            ),
            () => otp.claimLegacyPause()
          ),
      },
      epoch: () => "worker-1",
      binding: BINDING,
      account: "fixture",
      now: () => NOW,
      provider: async ({ activating }) =>
        runManagedProvider(
          {},
          async () => "synthetic",
          activating,
          async (_, requestOtp) => {
            logins++;
            // The single use must already be durable before the provider runs.
            assert.equal(existsSync(s.claimPath), true);
            if (failLogin instanceof Error) throw failLogin;
            if (failLogin) throw Error("synthetic credential detail");
            if (activating && challenge) await requestOtp();
            return { cookie: "fixture=synthetic" };
          }
        ),
      verify: async (options) =>
        (
          await new JiraTransport(options).request({
            path: "/rest/api/2/myself",
          })
        ).payload.active === true,
      fetchImpl: async () =>
        new Response(JSON.stringify({ active: true }), { status: 200 }),
    });
    return manager;
  };
  return {
    ...s,
    create,
    fail: (cause = true) => {
      failLogin = cause;
    },
    failLegacyBroker: () => {
      failLegacy = true;
    },
    setSession: (value) => {
      saved = value;
    },
    setLegacySession: (value) => {
      legacySaved = value;
    },
    saves: () => saves,
    counts: () => logins,
    paused: () => JSON.parse(readFileSync(s.statePath, "utf8")).paused,
  };
}

test("one confirmed recovery logs in, survives close, and preserves local login", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  const receipt = await f.create().login({ confirmLegacyPause: true });
  assert.deepEqual(receipt, {
    ok: true,
    outcome: "authenticated",
    verified: true,
    expiresAt: NOW + 8 * 60 * 60 * 1000,
  });
  assert.equal(f.counts(), 1);
  assert.equal(f.paused(), false);

  await f.create().close();
  assert.equal(f.paused(), true);
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts(), 1);

  // The ordinary local login stays available and is the recovery path.
  await f.create().login();
  assert.equal(f.counts(), 2);
  assert.equal(f.paused(), false);
});

test("a failed confirmed attempt spends the single use before the provider", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  f.fail();
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_LOGIN_FAILED")
  );
  assert.equal(f.counts(), 1);
  assert.equal(f.paused(), true);
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts(), 1);
});

test("an active session refuses recovery without spending the single use", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  f.setSession({
    id: "session-1",
    binding: BINDING,
    epoch: "worker-1",
    expiresAt: NOW + 1000,
    cookie: "fixture=synthetic",
  });
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts(), 0);
  assert.equal(existsSync(f.claimPath), false);
  f.setSession(null);
  await f.create().login({ confirmLegacyPause: true });
  assert.equal(f.counts(), 1);
});

test("recovery reads both local stores, file first, and never starts the broker", () => {
  const order = [];
  const old = {
    load: () => {
      order.push("legacy");
      return null;
    },
  };
  const missingFile = {
    load: () => {
      order.push("file");
      throw new ManagedAuthError();
    },
  };
  assert.equal(legacySessionCheck(missingFile, old)(), null);
  assert.deepEqual(order, ["file", "legacy"]);
  // A readable session file short-circuits before the legacy broker is read.
  order.length = 0;
  const held = legacySessionCheck(
    {
      load: () => {
        order.push("file");
        return { id: "session-1" };
      },
    },
    old
  );
  assert.deepEqual(held(), { id: "session-1" });
  assert.deepEqual(order, ["file"]);
  // A real local fault fails closed instead of reading as "no session".
  assert.throws(
    () =>
      legacySessionCheck(
        {
          load: () => {
            throw new ManagedAuthError(
              "JIRA_AUTH_LOCAL_UNAVAILABLE",
              "fixture store unavailable"
            );
          },
        },
        old
      )(),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
});

test("an active legacy broker session refuses recovery without spending the single use", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  // The readable session file is absent; only the legacy memory broker holds
  // a session. Recovery must refuse without claiming.
  f.setLegacySession({
    id: "legacy-1",
    binding: BINDING,
    epoch: "worker-1",
    expiresAt: NOW + 1000,
    cookie: "fixture=synthetic",
  });
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts(), 0);
  assert.equal(existsSync(f.claimPath), false);
  f.setLegacySession(null);
  await f.create().login({ confirmLegacyPause: true });
  assert.equal(f.counts(), 1);
});

test("an unreachable legacy broker fails closed without a claim or provider call", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  f.failLegacyBroker();
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_LOCAL_UNAVAILABLE")
  );
  assert.equal(f.counts(), 0);
  assert.equal(existsSync(f.claimPath), false);
});

test("a manual profile and a reuse request refuse the confirmation", async (t) => {
  const f = sessionFixture(t);
  f.write(legacyState());
  const manual = createSessionManager({
    vault: {
      load: () => null,
      save: () => {},
      clear: async () => {},
      exclusive: (fn) => fn(),
    },
    epoch: () => "worker-1",
    binding: BINDING,
    account: "fixture",
    now: () => NOW,
    provider: async () => {
      throw Error("must not run");
    },
    verify: async () => true,
  });
  await assert.rejects(
    manual.login({ confirmLegacyPause: true }),
    code("JIRA_AUTH_CONFIG")
  );
  await assert.rejects(
    f.create().login({ confirmLegacyPause: true, reuse: true }),
    code("JIRA_AUTH_CONFIG")
  );
  assert.equal(f.counts(), 0);
  assert.equal(existsSync(f.claimPath), false);
});

test("installed close clears both stores and only migration checks enrollment age", async (t) => {
  const calls = [];
  const store = { clear: () => calls.push("file"), load: () => null };
  const old = { clear: () => calls.push("broker"), load: () => null };
  const state = {
    lastIssuedAt: () => 60000,
    begin: (reuse) => calls.push(reuse),
    claimLegacyPause: () => calls.push("claim"),
  };
  wireRecovery(store, old, state);
  const file = sandbox(t).statePath;
  writeFileSync(file, "snapshot");
  assert.equal(
    recoverySnapshot(file, {
      lastIssuedAt: () => Date.now() + 1000,
    }).toString(),
    "snapshot"
  );
  assert.throws(() => recoverySnapshot(file, state, file), {
    code: "JIRA_AUTH_CONFIG",
  });
  assert.throws(() => recoverySnapshot(file, state), {
    code: "JIRA_AUTH_CONFIG",
  });
  store.beginLogin(false);
  store.beginLogin(true);
  await store.clear();
  assert.deepEqual(calls, [false, true, "file", "broker"]);
});

test("confirmed preflight preserves safe refusal codes", async (t) => {
  for (const reason of ["JIRA_AUTH_CONFIG", "JIRA_AUTH_LOCAL_UNAVAILABLE"]) {
    const f = sessionFixture(t);
    f.write(legacyState());
    f.fail(new ManagedAuthError(reason, "fixture detail"));
    await assert.rejects(
      f.create().login({ confirmLegacyPause: true }),
      (e) => code(reason)(e) && !e.message.includes("fixture detail")
    );
  }
});

test("bridge login publishes only typed receipts", async () => {
  const { receiptFromPayload } =
    await import("../../scripts/t_jira/bridge-client.mjs");
  const safe = {
    ok: true,
    outcome: "authenticated",
    verified: true,
    expiresAt: 1797089266413,
  };
  const read = (stdout) =>
    receiptFromPayload(
      { stdout, stderr: "914257", exit_code: 0, id: "job" },
      "job",
      "auth-login"
    );
  assert.deepEqual(read(JSON.stringify({ ...safe, extra: "914257" })), safe);
  for (const bad of ["", "914257", "otpauth://totp/test?secret=fixture"])
    assert.throws(
      () => read(bad),
      (e) =>
        e.code === "bridge_invalid_receipt" &&
        !JSON.stringify(e).includes("914257")
    );
});

test("migration rejects an enrollment accessed through a redirected directory", (t) => {
  const { dir, statePath } = sandbox(t);
  writeFileSync(statePath, "fixture");
  const link = join(dir, "alias");
  symlinkSync(dir, link, "junction");
  assert.throws(
    () => directRecoveryFile(statePath, join(link, "otp-state.json")),
    code("JIRA_AUTH_CONFIG")
  );
});

test("activation pins the new profile and spends its claim before login", async (t) => {
  const f = sessionFixture(t);
  const activate = (activateProfile = BINDING) =>
    f.create().login({ activateProfile });
  await assert.rejects(activate(FOREIGN), code("JIRA_AUTH_CONFIG"));
  assert.equal(f.counts(), 0);
  f.write(legacyState({ binding: FOREIGN }));
  assert.equal((await activate()).verified, true);
  assert.equal(f.paused(), false);
  await assert.rejects(activate(), code("JIRA_AUTH_PAUSED"));
  f.write(legacyState({ binding: FOREIGN }));
  await assert.rejects(activate(), code("JIRA_AUTH_PAUSED"));
  assert.equal(f.counts(), 1);
});

test("activation never retries a failed attempt or reopens a paused profile", async (t) => {
  const f = sessionFixture(t);
  const activate = () => f.create().login({ activateProfile: BINDING });
  f.fail();
  await assert.rejects(activate(), code("JIRA_AUTH_LOGIN_FAILED"));
  await assert.rejects(activate(), code("JIRA_AUTH_PAUSED"));
  assert.equal(f.counts(), 1);
});

test("provider success without OTP cannot save a session or replay activation", async (t) => {
  const f = sessionFixture(t, { challenge: false });
  const activate = () => f.create().login({ activateProfile: BINDING });
  await assert.rejects(activate(), code("JIRA_AUTH_CONFIG"));
  assert.equal(f.paused(), true);
  await assert.rejects(activate(), code("JIRA_AUTH_PAUSED"));
  assert.equal(f.saves(), 0);
  assert.equal(f.counts(), 1);
});
