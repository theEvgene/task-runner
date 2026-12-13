import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { Secret, TOTP } from "../../scripts/t-jira-otpauth-vendor.mjs";
import {
  checkEnrollmentUnchanged,
  createLoginGuard,
  parseBinding,
  otpProfile,
  otpState,
  otpSource,
} from "../../scripts/t-jira-auth-otp.mjs";
import { managedTransport } from "../../scripts/t-jira-auth-auto.mjs";
import {
  createSessionManager,
  ManagedAuthError,
} from "../../scripts/t-jira-auth-core.mjs";
import {
  JiraTransport,
  JiraAmbiguousOutcome,
} from "../../scripts/jira_protocol/protocol.mjs";

// Public RFC 6238 test vector, never an actual enrollment.
const profile = { issuer: "Fixture", label: "test", file: "fixture.uri" };
const reference = new TOTP({
  issuer: profile.issuer,
  label: profile.label,
  secret: Secret.fromUTF8("12345678901234567890"),
});
const uri = reference.toString();
const read = { path: "/rest/api/2/myself" };
const write = {
  method: "POST",
  path: "/rest/api/2/issue/LEL-1/comment",
  mutation: true,
};
const code = (expected) => (error) =>
  error instanceof ManagedAuthError && error.code === expected;
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "jira-otp-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const path = join(dir, "otp-state.json");
  const binding = "a".repeat(64);
  let failWrites = false;
  return {
    path,
    lockPath: join(dir, "login.lock"),
    failStateWrites: () => {
      failWrites = true;
    },
    state: () =>
      otpState(path, binding, (candidate) => {
        if (failWrites && candidate.endsWith(".tmp"))
          throw Error("fixture write failure");
      }),
  };
}

test("approved six-digit URI and RFC vector; foreign binding refused without secret detail", () => {
  const otp = parseBinding(uri, otpProfile(profile));
  assert.equal(otp.generate({ timestamp: 59000 }), "287082");
  for (const bad of [
    uri.replace("Fixture", "Other"),
    uri + "&digits=6",
    uri.replace("totp/", "hotp/"),
  ]) {
    assert.throws(
      () => parseBinding(bad, profile),
      (error) =>
        code("JIRA_AUTH_CONFIG")(error) &&
        !error.message.includes(reference.secret.base32)
    );
  }
});

test("two challenges reserve fresh time steps, across separate login callbacks too", async (t) => {
  const f = fixture(t),
    state = f.state();
  assert.throws(() => state.begin(true), code("JIRA_AUTH_PAUSED"));
  state.begin(false);
  let time = 31000;
  const make = () =>
    otpSource({
      otp: parseBinding(uri, profile),
      state: f.state(),
      now: () => time,
      sleep: async (ms) => {
        time += ms;
      },
    });
  const next = make();
  assert.equal(await next(), "287082");
  assert.equal(await next(), reference.generate({ timestamp: 60000 }));
  assert.equal(time, 60000);
  await assert.rejects(next(), code("JIRA_AUTH_LOGIN_FAILED"));
  const another = make();
  assert.equal(await another(), reference.generate({ timestamp: 90000 }));
  assert.equal(time, 90000);
  const saved = readFileSync(f.path, "utf8");
  assert.deepEqual(Object.keys(JSON.parse(saved)).sort(), [
    "binding",
    "lastIssuedAt",
    "paused",
  ]);
  assert.ok(!saved.includes(reference.secret.base32));
});

test("an enrollment file touched after the last issued step is refused", (t) => {
  const state = fixture(t).state();
  // Before the first issued code any metadata is acceptable: activation is the
  // step that binds this exact file.
  state.begin(false);
  checkEnrollmentUnchanged(state, { mtimeMs: 10 ** 15 });
  state.reserve(60000);
  const original = { mtimeMs: 60000, ctimeMs: 59999, birthtimeMs: 59998 };
  checkEnrollmentUnchanged(state, original);
  for (const stat of [
    undefined,
    {},
    ...Object.keys(original).flatMap((key) =>
      [NaN, 0, 60001].map((time) => ({ ...original, [key]: time }))
    ),
  ])
    assert.throws(
      () => checkEnrollmentUnchanged(state, stat),
      code("JIRA_AUTH_CONFIG")
    );
});

test("near-expiry interval and abort do not return a stale code", async (t) => {
  const state = fixture(t).state();
  state.begin(false);
  let time = 58000;
  const next = otpSource({
    otp: parseBinding(uri, profile),
    state,
    now: () => time,
    sleep: async (ms) => {
      time += ms;
    },
  });
  assert.equal(await next(), reference.generate({ timestamp: 60000 }));
  const signal = AbortSignal.abort();
  await assert.rejects(next(signal), code("JIRA_AUTH_LOGIN_FAILED"));
  assert.equal(state.lastIssuedAt(), 60000);
});

function sessionFixture(t) {
  const f = fixture(t);
  let saved,
    epoch = "worker-1",
    now = 100000,
    logins = 0,
    writes = 0,
    reads = 0,
    denied = false,
    failLogin = false,
    alwaysDenyRead = false;
  const create = (automatic = true) => {
    const state = f.state();
    const guard = createLoginGuard(f.lockPath, state);
    const manager = createSessionManager({
      vault: {
        load: () => saved,
        save: (value) => {
          saved = value;
        },
        invalidate: (id) => {
          if (saved?.id === id) saved = null;
        },
        clear: () =>
          guard.clear(() => {
            saved = null;
          }),
        exclusive: guard.exclusive,
        beginLogin: (reuse) => state.begin(reuse),
        finishLogin: () => state.enable(),
      },
      epoch: () => epoch,
      binding: "fixture",
      account: "fixture",
      now: () => now,
      provider: async () => {
        logins++;
        if (failLogin) throw Error("sensitive fixture detail");
        denied = false;
        return { cookie: "fixture=synthetic" };
      },
      verify: async (options) =>
        (
          await new JiraTransport(options).request({
            path: "/rest/api/2/myself",
          })
        ).payload.active === true,
      fetchImpl: async (url, opts) => {
        if (opts.method === "POST") {
          writes++;
          denied = true;
          return new Response(null, { status: 401 });
        }
        if (url.pathname !== "/rest/api/2/myself") {
          reads++;
          if (alwaysDenyRead) return new Response(null, { status: 401 });
        }
        if (denied) return new Response(null, { status: 401 });
        return new Response(
          JSON.stringify({ active: true, written: writes === 1 }),
          { status: 200 }
        );
      },
    });
    return { ...manager, automatic };
  };
  return {
    create,
    failStateWrites: f.failStateWrites,
    statePath: f.path,
    expire: () => {
      now += 9 * 3600000;
    },
    restart: () => {
      epoch = "worker-2";
    },
    deny: () => {
      denied = true;
    },
    fail: () => {
      failLogin = true;
    },
    denyEveryRead: () => {
      alwaysDenyRead = true;
    },
    counts: () => ({ logins, writes, reads }),
  };
}

test("one local activation enables reuse, expiry and restart; explicit close pauses", async (t) => {
  const f = sessionFixture(t);
  await assert.rejects(
    managedTransport(f.create(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts().logins, 0);
  await f.create().login();
  for (const advance of [() => {}, f.expire, f.restart]) {
    advance();
    const transport = await managedTransport(f.create(), true);
    assert.equal((await transport.request(read)).payload.active, true);
  }
  assert.equal(f.counts().logins, 3);
  await f.create().close();
  await assert.rejects(
    managedTransport(f.create(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts().logins, 3);
  await f.create().login();
  assert.equal(f.counts().logins, 4);
});

test("failed close pause clears the broker and retains the cross-process login lock", async (t) => {
  const f = sessionFixture(t);
  await f.create().login();
  assert.equal(JSON.parse(readFileSync(f.statePath, "utf8")).paused, false);
  f.failStateWrites();
  await assert.rejects(f.create().close(), code("JIRA_AUTH_LOCAL_UNAVAILABLE"));
  // The old enabled state is still present, but the memory session is gone.
  assert.equal(JSON.parse(readFileSync(f.statePath, "utf8")).paused, false);
  assert.throws(() => f.create().options(), code("JIRA_AUTH_REQUIRED"));
  // Fresh managers must not reauthenticate, even with that old enabled state.
  await assert.rejects(
    managedTransport(f.create(), true),
    code("JIRA_AUTH_BUSY")
  );
  await assert.rejects(f.create().login(), code("JIRA_AUTH_BUSY"));
  assert.equal(f.counts().logins, 1);
});

test("only one read recovery; uncertain writes are never replayed", async (t) => {
  const f = sessionFixture(t);
  await f.create().login();
  f.deny();
  const readTransport = await managedTransport(f.create(), true);
  const request = { path: "/rest/api/2/issue/LEL-1" };
  assert.equal((await readTransport.request(request)).payload.active, true);
  assert.deepEqual(f.counts(), { logins: 2, writes: 0, reads: 2 });
  const writer = await managedTransport(f.create());
  await assert.rejects(
    writer.request(write),
    (error) =>
      error instanceof JiraAmbiguousOutcome &&
      error.code === "JIRA_AUTH_REQUIRED"
  );
  assert.equal(writer.authRequired, true);
  assert.equal(f.counts().writes, 1);
  const resume = await managedTransport(f.create(), true);
  assert.equal((await resume.request(request)).payload.written, true);
  assert.deepEqual(f.counts(), { logins: 3, writes: 1, reads: 3 });
  f.denyEveryRead();
  const retry = await managedTransport(f.create(), true);
  await assert.rejects(retry.request(request), code("JIRA_AUTH_REQUIRED"));
  assert.deepEqual(f.counts(), { logins: 4, writes: 1, reads: 5 });
});

test("failed automatic login pauses future attempts; manual mode never auto-logs in", async (t) => {
  const f = sessionFixture(t);
  await assert.rejects(
    managedTransport(f.create(false)),
    code("JIRA_AUTH_REQUIRED")
  );
  await f.create().login();
  f.expire();
  f.fail();
  await assert.rejects(
    managedTransport(f.create(), true),
    (error) =>
      code("JIRA_AUTH_LOGIN_FAILED")(error) &&
      !error.message.includes("sensitive")
  );
  await assert.rejects(
    managedTransport(f.create(), true),
    code("JIRA_AUTH_PAUSED")
  );
  assert.equal(f.counts().logins, 2);
});
