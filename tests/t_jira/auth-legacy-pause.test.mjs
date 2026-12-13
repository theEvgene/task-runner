import test from "node:test";
import assert from "node:assert/strict";
import {
  existsSync,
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
  otpState,
} from "../../scripts/t-jira-auth-otp.mjs";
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
    state: (binding = BINDING) =>
      otpState(
        statePath,
        binding,
        () => {},
        () => NOW
      ),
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
// in-memory session and a synthetic provider that counts its calls.
function sessionFixture(t) {
  const s = sandbox(t);
  let saved = null,
    logins = 0,
    failLogin = false;
  const create = () => {
    const otp = s.state();
    const guard = createLoginGuard(s.lockPath, otp);
    const manager = createSessionManager({
      vault: {
        load: () => saved,
        save: (value) => {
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
        beginLogin: (reuse) => otp.begin(reuse),
        finishLogin: () => otp.enable(),
        claimLegacyPause: () =>
          claimLegacyPause(
            () => saved,
            () => otp.claimLegacyPause()
          ),
      },
      epoch: () => "worker-1",
      binding: BINDING,
      account: "fixture",
      now: () => NOW,
      provider: async () => {
        logins++;
        // The single use must already be durable before the provider runs.
        assert.equal(existsSync(s.claimPath), true);
        if (failLogin) throw Error("synthetic credential detail");
        return { cookie: "fixture=synthetic" };
      },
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
    fail: () => {
      failLogin = true;
    },
    setSession: (value) => {
      saved = value;
    },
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
