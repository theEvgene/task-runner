// Refusal boundaries for the observed cookie handoff: hostile forms, duplicate
// fields, foreign targets and cross-origin forwarding never reach the bridge
// or the Jira callback. Offline synthetic responses only.
import test from "node:test";
import assert from "node:assert/strict";
import { runLogin } from "../../scripts/t-jira-auth-idhub.mjs";
import { authDiagnostic } from "../../scripts/t-jira-auth-core.mjs";
import {
  AUTHORIZE,
  AUTHORIZE_PATH,
  CALLBACK,
  HANDOFF_FORM,
  IDP,
  LEGACY_COOKIES,
  LEGACY_SET,
  REENTRY,
  REENTRY_RELATIVE,
  SECOND_RELATIVE,
  bodies,
  fixture,
  json,
  legacyPost,
  page,
  redirect,
  respond,
  settings,
  twoHandoff,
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
const form = (attrs, inputs) =>
  `<html><body><form ${attrs}>${inputs}</form></body></html>`;
const input = (name, value = "x") =>
  `<input type="hidden" name="${name}" value="${value}"/>`;
const post = (action, fields = input("SetCookieModel", "synthetic-model")) =>
  form(`method="post" action="${action}"`, fields);
const leakProof = (error) => {
  const text = JSON.stringify({ ...error, message: error.message });
  for (const secret of ["synthetic-password", "654321", "synthetic-model"])
    assert.ok(!text.includes(secret), secret);
};

test("only the exact bridge form and target may be posted", async () => {
  const forms = [
    post(`${LEGACY_SET}?x=1`),
    post("http://twork.tinkoff.ru/auth/cookie/set"),
    post("https://twork.tinkoff.ru/auth/cookie/set/other"),
    post("https://evil.example.test/auth/cookie/set"),
    post(
      LEGACY_SET,
      input("SetCookieModel", "a") + input("SetCookieModel", "b")
    ),
    post(LEGACY_SET, input("SetCookieModel") + input("other", "x")),
    post(LEGACY_SET, '<input type="text" name="SetCookieModel" value="x"/>'),
    post(LEGACY_SET, input("SetCookieModel", "x".repeat(16385))),
    form(`method="get" action="${LEGACY_SET}"`, input("SetCookieModel", "x")),
    form(`method="post"`, input("SetCookieModel", "x")),
    `${HANDOFF_FORM}${HANDOFF_FORM}`,
    HANDOFF_FORM.replace("</form>", "<script>x</form>"),
    HANDOFF_FORM.replace('value="synthetic-model"', ""),
    HANDOFF_FORM.replace(
      `action="${LEGACY_SET}"`,
      `action="${LEGACY_SET}" action="${LEGACY_SET}"`
    ),
  ];
  for (const html of forms) {
    const fx = fixture({ handoff: () => page(html) });
    const error = await call(fx).then(
      () => assert.fail(`expected refusal: ${html.slice(0, 80)}`),
      (failure) => failure
    );
    assert.ok(refused(error), html.slice(0, 120));
    assert.equal(error.detail?.stage, "form-post", html.slice(0, 120));
    assert.equal(fx.counts.legacy, 0, html.slice(0, 120));
    assert.equal(fx.counts.authorize, 0, html.slice(0, 120));
    assert.equal(fx.counts.callback, 0, html.slice(0, 120));
    assert.ok(
      !fx.log.some((entry) => entry.origin === "https://evil.example.test")
    );
    leakProof(error);
  }
});

test("only the observed bridge response may continue the flow", async () => {
  const query = (extra = "", state = "state-1") =>
    `response_type=code&scope=openid&client_id=jira&state=${state}` +
    `&redirect_uri=${encodeURIComponent(
      "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc"
    )}&response_mode=query&nonce=nonce-1${extra}`;
  const location = (value) => `${IDP}/auth/connect/authorize/callback?${value}`;
  const responses = [
    () =>
      redirect(
        "https://evil.example.test/auth/connect/authorize/callback?state=x" +
          "&redirect_uri=https%3A%2F%2Fjira3.tcsbank.ru%2Fplugins%2Fservlet%2Fsamlsso%2Foidc",
        LEGACY_COOKIES
      ),
    () =>
      redirect(
        `http://idhub.example.test/auth/connect/authorize/callback?${query()}`,
        LEGACY_COOKIES
      ),
    () => redirect(`${IDP}/auth/other?${query()}`, LEGACY_COOKIES),
    () => redirect(location(query("&extra=1")), LEGACY_COOKIES),
    () =>
      redirect(location(query("", "state-1&state=state-2")), LEGACY_COOKIES),
    () => redirect(location("scope=openid&redirect_uri=x"), LEGACY_COOKIES),
    () =>
      redirect(
        location(
          query().replace(
            encodeURIComponent(
              "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc"
            ),
            encodeURIComponent(
              "https://evil.example.test/plugins/servlet/samlsso/oidc"
            )
          )
        ),
        LEGACY_COOKIES
      ),
    () =>
      redirect(
        location(
          query().replace(
            encodeURIComponent(
              "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc"
            ),
            encodeURIComponent("https://jira3.tcsbank.ru/other")
          )
        ),
        LEGACY_COOKIES
      ),
    () => redirect(`${location(query())}#fragment`, LEGACY_COOKIES),
    () =>
      new Response(null, {
        status: 303,
        headers: [["location", location(query())]],
      }),
    () => page("<html>unexpected</html>"),
    () => respond("", "text/html", 302),
    () => redirect(location(query()), []),
    () =>
      redirect(
        location(query()),
        Array.from({ length: 33 }, (_, index) => `c${index}=v; Path=/`)
      ),
  ];
  for (const [index, make] of responses.entries()) {
    const fx = fixture({ legacy: make });
    const error = await call(fx).then(
      () => assert.fail(`expected refusal: response ${index}`),
      (failure) => failure
    );
    assert.ok(refused(error), String(index));
    assert.equal(error.detail?.stage, "handoff", String(index));
    assert.equal(fx.counts.legacy, 1, String(index));
    assert.equal(fx.counts.authorize, 0, String(index));
    assert.equal(fx.counts.callback, 0, String(index));
    // The bridge request never forwards a modern cookie or XSRF token.
    assert.equal(legacyPost(fx)[0].headers.cookie, undefined, String(index));
    assert.equal(legacyPost(fx)[0].headers["x-xsrf-token"], undefined);
    leakProof(error);
  }
});

test("the first bridge answer requires the full observed OIDC key set", async () => {
  const query = (keys) =>
    AUTHORIZE.slice(AUTHORIZE.indexOf("?") + 1)
      .split("&")
      .filter((pair) => keys.includes(pair.split("=")[0]))
      .join("&");
  const required = [
    "response_type",
    "scope",
    "client_id",
    "state",
    "redirect_uri",
    "response_mode",
    "nonce",
  ];
  for (const missing of required) {
    const fx = fixture({
      legacy: () =>
        redirect(
          `${IDP}/auth/connect/authorize/callback?` +
            query(required.filter((key) => key !== missing)),
          LEGACY_COOKIES
        ),
    });
    const error = await call(fx).then(
      () => assert.fail(`expected refusal without ${missing}`),
      (failure) => failure
    );
    assert.ok(refused(error), missing);
    assert.equal(error.detail?.stage, "handoff", missing);
    assert.equal(error.detail?.reason, "redirect", missing);
    assert.deepEqual(authDiagnostic(error.detail), {
      stage: "handoff",
      reason: "redirect",
    });
    assert.equal(fx.counts.legacy, 1, missing);
    assert.equal(fx.counts.authorize, 0, missing);
    leakProof(error);
  }
});

test("a third bridge page refuses instead of looping", async () => {
  const fx = fixture({ authorize: () => page(HANDOFF_FORM) });
  const error = await call(fx).then(
    () => assert.fail("expected refusal"),
    (failure) => failure
  );
  assert.ok(refused(error));
  assert.equal(error.detail?.stage, "handoff");
  assert.equal(error.detail?.reason, "form-count");
  assert.equal(fx.counts.legacy, 2);
  assert.equal(fx.counts.callback, 0);
  assert.equal(bodies(fx).filter((body) => "password" in body).length, 1);
});

test("the legacy host is never a login or API origin", async () => {
  const cases = [
    {
      name: "completion redirect",
      over: {
        password: () =>
          json({
            currentStep: "Complete",
            redirectUrl: "https://twork.tinkoff.ru/auth/cookie/set",
          }),
      },
      passwordPosts: 1,
    },
    {
      name: "profile origin",
      over: {},
      extra: { settings: { idHubOrigins: ["https://twork.tinkoff.ru"] } },
      passwordPosts: 0,
    },
  ];
  for (const item of cases) {
    const fx = fixture(item.over);
    const error = await call(fx, item.extra).then(
      () => assert.fail(`expected refusal: ${item.name}`),
      (failure) => failure
    );
    assert.ok(error?.code === "JIRA_AUTH_CONFIG" || refused(error), item.name);
    assert.equal(fx.counts.legacy, 0, item.name);
    assert.equal(fx.counts.password, item.passwordPosts, item.name);
    assert.equal(fx.counts.callback, 0, item.name);
    assert.ok(
      !fx.log.some((entry) => entry.origin === "https://twork.tinkoff.ru"),
      item.name
    );
  }
});

// The second bridge answer after the re-entry TOTP is the last unobserved wire
// shape. It is accepted only as a repeat of the same authorize context already
// validated, and each refusal class stays a distinct fixed code.
test("the post-reentry second handoff refuses absent, boundary, query and context", async () => {
  const q = AUTHORIZE_PATH.slice(AUTHORIZE_PATH.indexOf("?") + 1);
  const absolute = (extra = "") =>
    `${IDP}/auth/connect/authorize/callback?${q}${extra}`;
  const replace = (from, to) => AUTHORIZE_PATH.replace(from, to);
  const cases = [
    {
      name: "missing Location",
      second: () => respond("", "text/html", 302, LEGACY_COOKIES),
      reason: "handoff-missing",
    },
    {
      name: "foreign absolute origin",
      second: () =>
        redirect(
          `https://evil.example.test/auth/connect/authorize/callback?${q}`,
          LEGACY_COOKIES
        ),
      reason: "handoff-boundary",
    },
    {
      name: "plain http absolute",
      second: () =>
        redirect(
          `http://idhub.example.test/auth/connect/authorize/callback?${q}`,
          LEGACY_COOKIES
        ),
      reason: "handoff-boundary",
    },
    {
      name: "network-path",
      second: () =>
        redirect(`//evil.example.test${AUTHORIZE_PATH}`, LEGACY_COOKIES),
      reason: "handoff-boundary",
    },
    {
      name: "backslash",
      second: () =>
        redirect(AUTHORIZE_PATH.replace("/auth/", "/auth\\"), LEGACY_COOKIES),
      reason: "handoff-boundary",
    },
    {
      name: "another authorize path",
      second: () =>
        redirect(
          replace("/authorize/callback", "/authorize/x"),
          LEGACY_COOKIES
        ),
      reason: "handoff-boundary",
    },
    {
      name: "fragment",
      second: () => redirect(`${AUTHORIZE_PATH}#fragment`, LEGACY_COOKIES),
      reason: "handoff-boundary",
    },
    {
      name: "unknown query key",
      second: () => redirect(absolute("&prompt=login"), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "duplicate query key",
      second: () => redirect(absolute("&state=state-1"), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "empty query value",
      second: () =>
        redirect(replace("nonce=nonce-1", "nonce="), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing state",
      second: () => redirect(replace("&state=state-1", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing nonce",
      second: () => redirect(replace("&nonce=nonce-1", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing scope",
      second: () => redirect(replace("&scope=openid", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing client_id",
      second: () => redirect(replace("&client_id=jira", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing response_type",
      second: () =>
        redirect(replace("response_type=code&", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "missing response_mode",
      second: () =>
        redirect(replace("&response_mode=query", ""), LEGACY_COOKIES),
      reason: "handoff-query",
    },
    {
      name: "altered state",
      second: () =>
        redirect(replace("state=state-1", "state=state-9"), LEGACY_COOKIES),
      reason: "handoff-context",
    },
    {
      name: "altered nonce",
      second: () =>
        redirect(replace("nonce=nonce-1", "nonce=nonce-9"), LEGACY_COOKIES),
      reason: "handoff-context",
    },
    {
      name: "altered client_id",
      second: () =>
        redirect(replace("client_id=jira", "client_id=other"), LEGACY_COOKIES),
      reason: "handoff-context",
    },
    {
      name: "altered redirect_uri",
      second: () =>
        redirect(
          replace(
            encodeURIComponent(CALLBACK),
            encodeURIComponent("https://jira3.tcsbank.ru/other")
          ),
          LEGACY_COOKIES
        ),
      reason: "handoff-context",
    },
    {
      name: "different acr_values",
      second: () =>
        redirect(replace("urn%3Afixture", "urn%3Aother"), LEGACY_COOKIES),
      reason: "handoff-context",
    },
    {
      name: "unexpected acr_values",
      second: () => redirect(AUTHORIZE_PATH, LEGACY_COOKIES),
      reentry: REENTRY,
      reason: "handoff-context",
    },
    {
      name: "wrong second status",
      second: () =>
        new Response(null, {
          status: 303,
          headers: [
            ["location", SECOND_RELATIVE],
            ...LEGACY_COOKIES.map((cookie) => ["set-cookie", cookie]),
          ],
        }),
      reason: "http-status",
      status: 303,
    },
  ];
  const contextLeakProof = (error) => {
    const text = JSON.stringify({ ...error, message: error.message });
    for (const secret of [
      "state-1",
      "nonce-1",
      "urn:fixture",
      "urn%3Afixture",
      "urn:other",
      "authorize/callback",
      "client_id",
      "redirect_uri",
      "acr_values",
      "evil.example.test",
      "synthetic-password",
      "654321",
      "synthetic-model",
      "synthetic-saml",
    ])
      assert.ok(!text.includes(secret), secret);
  };
  for (const item of cases) {
    const fx = twoHandoff(item.second, {
      reentry: item.reentry ?? REENTRY_RELATIVE,
    });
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
    assert.equal(error.detail?.stage, "handoff-reentry", item.name);
    assert.equal(error.detail?.reason, item.reason, item.name);
    assert.equal(error.detail?.status, item.status, item.name);
    assert.deepEqual(
      authDiagnostic(error.detail),
      item.status === undefined
        ? { stage: "handoff-reentry", reason: item.reason }
        : {
            stage: "handoff-reentry",
            reason: item.reason,
            status: item.status,
          },
      item.name
    );
    assert.equal(prompts, 1, item.name);
    assert.equal(fx.counts.password, 1, item.name);
    assert.equal(fx.counts.legacy, 2, item.name);
    assert.equal(fx.counts.authorize, 2, item.name);
    assert.equal(fx.counts.callback, 0, item.name);
    assert.ok(
      !fx.log.some((entry) => entry.origin === "https://evil.example.test"),
      item.name
    );
    for (const entry of legacyPost(fx)) {
      assert.equal(entry.headers["x-xsrf-token"], undefined, item.name);
      assert.ok(
        !/idp_session|XSRF-TOKEN|JSESSIONID|JiraSDSamlsso|atlassian\.xsrf/.test(
          entry.headers.cookie ?? ""
        ),
        item.name
      );
    }
    contextLeakProof(error);
  }
});
