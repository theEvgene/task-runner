// Observed direct-HTTP cookie handoff: the success path, authoritative cookie
// scoping and the bounded login re-entry. Offline synthetic responses only.
import test from "node:test";
import assert from "node:assert/strict";
import { runLogin } from "../../scripts/t-jira-auth-idhub.mjs";
import {
  AUTHORIZE,
  AUTHORIZE2,
  AUTHORIZE_PATH,
  CALLBACK,
  IDP,
  JIRA,
  LEGACY_SET,
  OIDC,
  REENTRY,
  REENTRY_RELATIVE,
  bodies,
  fixture,
  json,
  legacyPost,
  redirect,
  settings,
} from "./fixtures/idhub-handoff.mjs";

const call = (fx, extra = {}) =>
  runLogin({
    account: "fixture",
    password: "synthetic-password",
    requestOtp: extra.requestOtp ?? (async () => "654321"),
    settings: settings(extra.settings),
    fetchImpl: fx.fetchImpl,
    timeoutMs: 1000,
    now: () => 0,
  });
const refused = (error) => error?.code === "JIRA_AUTH_LOGIN_FAILED";
const cookieOf = (entry) => entry.headers.cookie ?? "";
const LEGACY_ORIGIN = "https://twork.tinkoff.ru";

test("the observed cookie handoff completes without repeating the password", async () => {
  const fx = fixture();
  let prompts = 0;
  const result = await call(fx, {
    requestOtp: async () => {
      prompts += 1;
      return "654321";
    },
  });
  assert.deepEqual(result, {
    cookie:
      "JSESSIONID=callback-session; JiraSDSamlssoLoginV2=synthetic-saml; atlassian.xsrf.token=final-xsrf",
  });
  assert.equal(prompts, 1);
  assert.deepEqual(fx.counts, {
    getState: 2,
    authorize: 2,
    legacy: 1,
    password: 1,
    totp: 1,
    callback: 1,
  });
  // The bridge received exactly one field, no cookie and no modern XSRF token.
  const [legacy] = legacyPost(fx);
  assert.equal(legacy.body, "SetCookieModel=synthetic-model");
  assert.equal(
    legacy.headers["content-type"],
    "application/x-www-form-urlencoded"
  );
  assert.equal(legacy.headers.cookie, undefined);
  assert.equal(legacy.headers["x-xsrf-token"], undefined);
  // The re-entry forwards only the server returnUrl; the password is never
  // resent and the confirmed Totp state supplies the operator code.
  const [state, password, reentryState, totp] = bodies(fx);
  assert.equal(bodies(fx).length, 4);
  assert.deepEqual(state, {
    returnUrl: OIDC,
    registrationUrl: `${IDP}/spa/registration`,
    acrValues: "urn:fixture",
    maxAge: "600",
  });
  assert.equal(password.action, "EnterPassword");
  assert.equal(password.password, "synthetic-password");
  assert.equal(password.currentStep, "LoginPassword");
  assert.equal(password.loginStateId, "state-1");
  assert.deepEqual(reentryState, { returnUrl: AUTHORIZE });
  assert.equal(totp.action, "EnterTotp");
  assert.equal(totp.totpCode, "654321");
  assert.equal(totp.currentStep, "Totp");
  assert.equal(totp.loginStateId, "state-2");
  assert.equal(totp.returnUrl, AUTHORIZE);
  assert.equal(bodies(fx).filter((body) => "password" in body).length, 1);
  assert.ok(!bodies(fx).some((body) => "visitorId" in body));
  // XSRF is taken from the modern jar only.
  const postHeaders = fx.log
    .filter((entry) => entry.origin === IDP && entry.method === "POST")
    .map((entry) => entry.headers["x-xsrf-token"]);
  assert.deepEqual(postHeaders, [
    "initial+fixture",
    "rotated+fixture",
    "reentry+fixture",
    "rotated+fixture",
  ]);
  // No request leaves the pinned origins and cookies never cross scopes.
  for (const entry of fx.log) {
    assert.ok([IDP, JIRA, "https://twork.tinkoff.ru"].includes(entry.origin));
    const cookie = cookieOf(entry);
    if (entry.origin === "https://twork.tinkoff.ru") assert.equal(cookie, "");
    else assert.ok(!/legacy_/.test(cookie), entry.url);
    if (entry.origin === JIRA)
      assert.ok(!/idp_session|XSRF-TOKEN/.test(cookie), entry.url);
    if (entry.origin === IDP)
      assert.ok(!/JSESSIONID|JiraSDSamlsso|atlassian\.xsrf/.test(cookie));
  }
  // The authorize callback carries modern cookies only, never legacy ones.
  const authorizeGets = fx.log.filter(
    (entry) => entry.origin === IDP && entry.url === AUTHORIZE
  );
  assert.equal(authorizeGets.length, 1);
  assert.ok(/idp_session=idp-one/.test(cookieOf(authorizeGets[0])));
});

test("the observed root-relative re-entry echoes the exact returnUrl", async () => {
  let authorize = 0;
  const fx = fixture({
    authorize: () => {
      authorize += 1;
      return authorize === 1
        ? redirect(REENTRY_RELATIVE)
        : redirect(`${CALLBACK}?code=code-1&state=state-2`);
    },
  });
  const result = await call(fx);
  assert.deepEqual(result, {
    cookie:
      "JSESSIONID=callback-session; JiraSDSamlssoLoginV2=synthetic-saml; atlassian.xsrf.token=final-xsrf",
  });
  assert.deepEqual(fx.counts, {
    getState: 2,
    authorize: 2,
    legacy: 1,
    password: 1,
    totp: 1,
    callback: 1,
  });
  // The server's root-relative returnUrl is forwarded verbatim to get-state and
  // the TOTP request; the provider resolves it only to verify the context.
  assert.equal(bodies(fx).length, 4);
  const [, , reentryState, totp] = bodies(fx);
  assert.deepEqual(reentryState, { returnUrl: AUTHORIZE_PATH });
  assert.equal(totp.action, "EnterTotp");
  assert.equal(totp.returnUrl, AUTHORIZE_PATH);
  assert.equal(bodies(fx).filter((body) => "password" in body).length, 1);
});

test("server cookies cannot widen their host scope", async () => {
  const fx = fixture({
    legacy: () =>
      redirect(AUTHORIZE, [
        "legacy_session=one; Path=/; Domain=twork.tinkoff.ru; Secure",
        "leak=must-drop; Path=/; Domain=tbank.ru",
        "modern_leak=must-drop; Path=/; Domain=idhub.example.test",
      ]),
  });
  await call(fx);
  assert.equal(legacyPost(fx).length, 1);
  for (const entry of fx.log) {
    if (entry.origin === LEGACY_ORIGIN) continue;
    const cookie = cookieOf(entry);
    assert.ok(
      !/(^|; )leak=|modern_leak|legacy_session/.test(cookie),
      entry.url
    );
  }
  assert.equal(legacyPost(fx)[0].headers.cookie, undefined);
});

test("re-entry never repeats the password and accepts only confirmed Totp", async () => {
  const states = [
    { currentStep: "LoginPassword", actions: ["EnterPassword"] },
    { currentStep: "Complete", redirectUrl: AUTHORIZE2 },
    { currentStep: "Sms", actions: ["EnterSms"] },
    { currentStep: "Fido2Attestated" },
    { currentStep: "Totp", actions: ["ChangeToSms"] },
    { currentStep: "Totp", actions: ["EnterTotp"], errorCode: "refused" },
  ];
  for (const state of states) {
    const fx = fixture({ reentryState: () => json(state) });
    let prompts = 0;
    const error = await call(fx, {
      requestOtp: async () => {
        prompts += 1;
        return "654321";
      },
    }).then(
      () => assert.fail("the synthetic re-entry was expected to refuse"),
      (failure) => failure
    );
    assert.ok(refused(error), JSON.stringify(state));
    assert.equal(error.detail?.stage, "reentry", JSON.stringify(state));
    assert.equal(fx.counts.password, 1, JSON.stringify(state));
    assert.equal(prompts, 0, JSON.stringify(state));
    assert.equal(fx.counts.callback, 0, JSON.stringify(state));
  }
});

test("the observed re-entry is single-use, exact and same-origin", async () => {
  const loginWith = (value) =>
    `${IDP}/spa/login?returnUrl=${encodeURIComponent(value)}`;
  const cases = [
    { name: "second re-entry", prompts: 1, reason: "step", at: () => REENTRY },
    {
      name: "extra login query key",
      prompts: 0,
      reason: "page",
      at: () => `${REENTRY}&extra=1`,
    },
    {
      name: "foreign returnUrl",
      prompts: 0,
      reason: "page",
      at: () =>
        `${IDP}/spa/login?returnUrl=${encodeURIComponent(
          "https://evil.example.test/authorize"
        )}`,
    },
    {
      name: "missing returnUrl",
      prompts: 0,
      reason: "page",
      at: () => `${IDP}/spa/login`,
    },
    {
      name: "network-path returnUrl",
      prompts: 0,
      reason: "page",
      at: () => loginWith(`//idhub.example.test${AUTHORIZE_PATH}`),
    },
    {
      name: "backslash returnUrl",
      prompts: 0,
      reason: "page",
      at: () =>
        loginWith("\\\\idhub.example.test\\auth\\connect\\authorize\\callback"),
    },
    {
      name: "another relative path",
      prompts: 0,
      reason: "page",
      at: () =>
        loginWith(
          AUTHORIZE_PATH.replace("/authorize/callback", "/authorize/x")
        ),
    },
    {
      name: "altered relative state",
      prompts: 0,
      reason: "page",
      at: () =>
        loginWith(AUTHORIZE_PATH.replace("state=state-1", "state=state-9")),
    },
    {
      name: "missing relative nonce",
      prompts: 0,
      reason: "page",
      at: () => loginWith(AUTHORIZE_PATH.replace("&nonce=nonce-1", "")),
    },
    {
      name: "altered relative redirect_uri",
      prompts: 0,
      reason: "page",
      at: () =>
        loginWith(
          AUTHORIZE_PATH.replace(
            encodeURIComponent(CALLBACK),
            encodeURIComponent("https://jira3.tcsbank.ru/other")
          )
        ),
    },
    {
      name: "absolute foreign path",
      prompts: 0,
      reason: "page",
      at: () =>
        loginWith(
          `https://idhub.example.test/auth/connect/authorize/x?` +
            AUTHORIZE.split("?")[1]
        ),
    },
    {
      name: "absolute altered state",
      prompts: 0,
      reason: "page",
      at: () => loginWith(AUTHORIZE.replace("state=state-1", "state=state-9")),
    },
    {
      name: "absolute missing nonce",
      prompts: 0,
      reason: "page",
      at: () => loginWith(AUTHORIZE.replace("&nonce=nonce-1", "")),
    },
  ];
  for (const item of cases) {
    const fx = fixture({ authorize: () => redirect(item.at()) });
    let prompts = 0;
    const error = await call(fx, {
      requestOtp: async () => {
        prompts += 1;
        return "654321";
      },
    }).then(
      () => assert.fail(`expected refusal: ${item.name}`),
      (failure) => failure
    );
    assert.ok(refused(error), item.name);
    assert.equal(error.detail?.stage, "reentry", item.name);
    assert.equal(error.detail?.reason, item.reason, item.name);
    assert.equal(fx.counts.password, 1, item.name);
    assert.equal(fx.counts.callback, 0, item.name);
    assert.equal(prompts, item.prompts, item.name);
    assert.ok(
      !fx.log.some((entry) => entry.origin === "https://evil.example.test"),
      item.name
    );
  }
});

test("completion must stay on the pinned ID Hub origin", async () => {
  const fx = fixture({
    password: () =>
      json({
        currentStep: "Complete",
        redirectUrl: "https://evil.example.test/x",
      }),
  });
  await assert.rejects(call(fx), refused);
  assert.equal(fx.counts.legacy, 0);
  assert.equal(fx.counts.authorize, 0);
  assert.ok(
    !fx.log.some((entry) => entry.origin === "https://evil.example.test")
  );
});
