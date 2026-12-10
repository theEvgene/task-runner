// Refusal boundaries for the observed cookie handoff: hostile forms, duplicate
// fields, foreign targets and cross-origin forwarding never reach the bridge
// or the Jira callback. Offline synthetic responses only.
import test from "node:test";
import assert from "node:assert/strict";
import { runLogin } from "../../scripts/t-jira-auth-idhub.mjs";
import {
  AUTHORIZE,
  HANDOFF_FORM,
  IDP,
  LEGACY_COOKIES,
  LEGACY_SET,
  bodies,
  fixture,
  json,
  legacyPost,
  page,
  redirect,
  respond,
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
