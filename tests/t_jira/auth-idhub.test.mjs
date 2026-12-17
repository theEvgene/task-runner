import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createHash } from "node:crypto";
import {
  runLogin,
  parseIdHubSettings,
  cookieHeader,
} from "../../scripts/t-jira-auth-idhub.mjs";
import { runProvider } from "../../scripts/t-jira-auth-provider.mjs";

const IDP = "https://idhub.example.test";
const START =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const CALLBACK = "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc";
const LANDING =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const OIDC = `${IDP}/auth/oidc/authorize?x=fixture`;
const LOGIN =
  `${IDP}/spa/login?returnUrl=${encodeURIComponent(OIDC)}` +
  `&registration_uri=${encodeURIComponent(`${IDP}/spa/registration`)}` +
  "&acr_values=urn:fixture&max_age=600";
const FORM =
  `<html><body><form method="post" action="${CALLBACK}">` +
  '<input type="hidden" name="code" value="code-1"/>' +
  '<input type="hidden" name="state" value="a&amp;b"/>' +
  "</form></body></html>";
const COOKIES = [
  {
    name: "JSESSIONID",
    value: "synthetic-jsession",
    domain: "jira3.tcsbank.ru",
  },
  {
    name: "JiraSDSamlssoLoginV2",
    value: "synthetic-saml",
    domain: "jira3.tcsbank.ru",
  },
  {
    name: "atlassian.xsrf.token",
    value: "synthetic-xsrf",
    domain: ".tcsbank.ru",
  },
  { name: "unlisted", value: "must-not-appear", domain: "jira3.tcsbank.ru" },
];
const settings = (extra = {}) => ({
  schema: "t-jira-idhub/2",
  startUrl: START,
  idHubOrigins: [IDP],
  apiBasePath: "/auth",
  loginPath: "/spa/login",
  callbacks: [CALLBACK],
  landingPaths: ["https://jira3.tcsbank.ru/secure/RapidBoard.jspa"],
  cookieNames: ["JSESSIONID", "JiraSDSamlssoLoginV2", "atlassian.xsrf.token"],
  ...extra,
});
const respond = (body, type = "text/html", status = 200, cookies = []) =>
  new Response(body, {
    status,
    headers: [
      ["content-type", type],
      ...cookies.map((cookie) => ["set-cookie", cookie]),
    ],
  });
const json = (value, cookies = []) =>
  respond(JSON.stringify(value), "application/json", 200, cookies);
const page = (html, cookies = []) => respond(html, "text/html", 200, cookies);
const redirect = (location, cookies = []) =>
  new Response(null, {
    status: 302,
    headers: [
      ["location", location],
      ...cookies.map((cookie) => ["set-cookie", cookie]),
    ],
  });
const DB = {
  currentStep: "LoginPassword",
  actions: ["EnterPassword"],
  loginStateId: "state-1",
};
const CHALLENGE = {
  currentStep: "Totp",
  actions: ["EnterTotp", "ChangeToSms", "Prev"],
  loginStateId: "state-2",
};
// Scripted first-party HTTP server: no network, browser, files or credentials.
function fixture(options = {}) {
  const log = [];
  let started = false;
  const pick = (name, fallback) => options[name] ?? fallback;
  const fetchImpl = async (input, init = {}) => {
    const url = new URL(String(input));
    const method = init.method ?? "GET";
    const body = init.body === undefined ? undefined : String(init.body);
    log.push({
      url: url.href,
      origin: url.origin,
      method,
      headers: { ...init.headers },
      body,
    });
    if (method === "GET" && url.href === START && !started) {
      started = true;
      return pick(
        "start",
        redirect(LOGIN, [
          "JSESSIONID=start-session; Path=/; Secure; HttpOnly",
          "atlassian.xsrf.token=pre-xsrf; Path=/",
        ])
      );
    }
    if (method === "GET" && url.href === LOGIN)
      return pick(
        "login",
        page("<html>login</html>", [
          "XSRF-TOKEN=initial%2Bfixture; Path=/auth; Secure",
        ])
      );
    if (method === "POST" && url.href === `${IDP}/auth/api/login/get-state`)
      return pick(
        "getState",
        json(DB, [
          "idp_session=idp-one; Path=/auth; HttpOnly",
          "XSRF-TOKEN=rotated%2Bfixture; Path=/auth; Secure",
        ])
      );
    if (method === "POST" && url.href === `${IDP}/auth/api/login/request`) {
      const payload = JSON.parse(body);
      if (payload.action === "EnterPassword")
        return pick(
          "password",
          json({
            currentStep: "Complete",
            redirectUrl: OIDC,
          })
        );
      if (payload.action === "EnterTotp")
        return pick(
          "totp",
          json({ currentStep: "Complete", redirectUrl: OIDC })
        );
    }
    if (method === "GET" && url.href === OIDC) return pick("oidc", page(FORM));
    if (method === "POST" && url.href === CALLBACK)
      return pick(
        "callback",
        redirect(LANDING, [
          "JSESSIONID=callback-session; Path=/; Secure; HttpOnly",
          "JiraSDSamlssoLoginV2=synthetic-saml; Path=/",
        ])
      );
    if (method === "GET" && url.href === LANDING)
      return pick(
        "landing",
        page("<html>board</html>", ["atlassian.xsrf.token=final-xsrf; Path=/"])
      );
    return respond("not found", "text/plain", 404);
  };
  return { log, fetchImpl };
}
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
const refused = (code) => (error) => error?.code === code;
const bodies = (fx) => idpPost(fx).map((entry) => JSON.parse(entry.body));
const idpPost = (fx) =>
  fx.log.filter((entry) => entry.origin === IDP && entry.method === "POST");
const callbackPost = (fx) =>
  fx.log.filter((entry) => entry.method === "POST" && entry.url === CALLBACK);

test("direct HTTP happy path preserves server state and prompts once for TOTP", async () => {
  const fx = fixture({ password: json(CHALLENGE) });
  let prompts = 0;
  const result = await call(fx, {
    requestOtp: async () => {
      prompts++;
      return "654321";
    },
  });
  assert.deepEqual(result, {
    cookie:
      "JSESSIONID=callback-session; JiraSDSamlssoLoginV2=synthetic-saml; atlassian.xsrf.token=final-xsrf",
  });
  assert.equal(prompts, 1);
  assert.deepEqual(
    idpPost(fx).map((entry) => entry.headers["x-xsrf-token"]),
    ["initial+fixture", "rotated+fixture", "rotated+fixture"]
  );
  assert.ok(
    fx.log
      .filter((entry) => entry.origin !== IDP)
      .every(
        (entry) =>
          !entry.headers["x-xsrf-token"] &&
          !entry.headers.cookie?.includes("XSRF-TOKEN=")
      )
  );
  const [state, password, totp] = bodies(fx);
  assert.deepEqual(state, {
    returnUrl: OIDC,
    registrationUrl: `${IDP}/spa/registration`,
    acrValues: "urn:fixture",
    maxAge: "600",
  });
  assert.equal(password.action, "EnterPassword");
  assert.equal(password.login, "fixture");
  assert.equal(password.password, "synthetic-password");
  assert.equal(password.currentStep, "LoginPassword");
  assert.equal(password.loginStateId, "state-1");
  assert.equal(totp.action, "EnterTotp");
  assert.equal(totp.totpCode, "654321");
  assert.equal(totp.currentStep, "Totp");
  assert.equal(totp.loginStateId, "state-2");
  assert.ok(!bodies(fx).some((body) => "visitorId" in body));
  assert.equal(callbackPost(fx).length, 1);
  assert.equal(callbackPost(fx)[0].body, "code=code-1&state=a%26b");
  assert.ok(!JSON.stringify(result).includes("synthetic-password"));
  assert.ok(!JSON.stringify(result).includes("654321"));
  // Jira and ID Hub cookies never cross scopes.
  for (const entry of fx.log) {
    const cookie = entry.headers.cookie ?? "";
    if (entry.origin === IDP)
      assert.ok(!/JSESSIONID|JiraSDSamlsso|atlassian\.xsrf/.test(cookie));
    else assert.ok(!/idp_session/.test(cookie));
  }
});

test("a server-complete password step needs no OTP prompt", async () => {
  const fx = fixture();
  let prompts = 0;
  const result = await call(fx, {
    requestOtp: async () => {
      prompts++;
      return "654321";
    },
  });
  assert.equal(prompts, 0);
  assert.ok(result.cookie.startsWith("JSESSIONID=callback-session"));
});

test("unknown, refused, cooldown and enrollment states stop without an OTP prompt", async () => {
  const states = [
    { currentStep: "Sms", actions: ["EnterSms"] },
    { currentStep: "Fido2Attestated" },
    { currentStep: "LoginPassword", errorCode: "wrong_password" },
    { currentStep: "LoginPassword", hasValidationFailed: true },
    { currentStep: "Totp", actions: ["ChangeToSms"] },
    {
      currentStep: "Totp",
      actions: ["EnterTotp"],
      loginStepCooldown: { state: "Cooldown" },
    },
    { currentStep: "Complete", redirectUrl: OIDC, createTotpAfterLogin: true },
  ];
  for (const password of states) {
    const fx = fixture({ password: json(password) });
    let prompts = 0;
    await assert.rejects(
      call(fx, {
        requestOtp: async () => {
          prompts++;
          return "654321";
        },
      }),
      refused("JIRA_AUTH_LOGIN_FAILED")
    );
    assert.equal(prompts, 0, JSON.stringify(password));
    assert.ok(!fx.log.some((entry) => /totpCode/.test(entry.body ?? "")));
    assert.equal(callbackPost(fx).length, 0);
  }
});

test("an invalid one-time code is never sent", async () => {
  for (const code of ["12ab", "12345", "1234567", ""]) {
    const fx = fixture({ password: json(CHALLENGE) });
    let prompts = 0;
    await assert.rejects(
      call(fx, {
        requestOtp: async () => {
          prompts++;
          return code;
        },
      }),
      refused("JIRA_AUTH_LOGIN_FAILED")
    );
    assert.equal(prompts, 1);
    assert.ok(!fx.log.some((entry) => /totpCode/.test(entry.body ?? "")));
  }
});

test("unverified login origin, path or redirect chain never receives credentials", async () => {
  const cases = [
    { start: redirect("https://evil.example.test/spa/login?returnUrl=x") },
    { start: redirect("http://idhub.example.test/spa/login?returnUrl=x") },
    { start: redirect(`${IDP}/spa/other?returnUrl=x`) },
    { start: redirect("https://jira3.tcsbank.ru/login.jsp") },
    { login: respond("<html>moved</html>", "text/html", 500) },
    {
      start: redirect(LOGIN),
      login: respond("<html>error</html>", "application/json", 200),
    },
  ];
  for (const options of cases) {
    const fx = fixture(options);
    await assert.rejects(call(fx), refused("JIRA_AUTH_LOGIN_FAILED"));
    assert.equal(idpPost(fx).length, 0, JSON.stringify(options));
    assert.ok(
      !fx.log.some((entry) => entry.body?.includes("synthetic-password"))
    );
  }
});

test("standard auto-submit form is parsed without executing scripts", async () => {
  const html = FORM.replace(
    "</form></body>",
    '<noscript><input type="submit" value="Continue"></noscript></form>' +
      "<script>document.forms[0].submit()</script></body>"
  );
  const fx = fixture({ oidc: page(html) });
  await call(fx);
  assert.equal(callbackPost(fx).length, 1);
  assert.equal(callbackPost(fx)[0].body, "code=code-1&state=a%26b");
});

test("only the expected OIDC form_post reaches the pinned callback", async () => {
  const forms = [
    `<form method="post" action="https://evil.example.test/x"><input type="hidden" name="code" value="c"/></form>`,
    `<form method="get" action="${CALLBACK}"><input type="hidden" name="code" value="c"/></form>`,
    `<form method="post" action="${CALLBACK}"></form>`,
    `<form method="post" action="${CALLBACK}"><input type="text" name="code" value="c"/></form>`,
    `<form method="post" action="/plugins/servlet/samlsso/oidc"><input type="hidden" name="code" value="c"/></form>`,
    `${FORM}<form method="post" action="${CALLBACK}"><input type="hidden" name="code" value="c"/></form>`,
    `<form method="post" action="${CALLBACK}"><script>x</script><input type="hidden" name="code" value="c"/></form>`,
    `<form method="post" action="${CALLBACK}"><input type="hidden" name="code" value="c"/><input type="hidden" name="code" value="d"/></form>`,
  ];
  for (const html of forms) {
    const fx = fixture({ oidc: page(html) });
    await assert.rejects(call(fx), refused("JIRA_AUTH_LOGIN_FAILED"));
    assert.equal(callbackPost(fx).length, 0, html);
  }
  const notHtml = fixture({
    oidc: respond(JSON.stringify({ ok: true }), "application/json"),
  });
  await assert.rejects(call(notHtml), refused("JIRA_AUTH_LOGIN_FAILED"));
  const evilRedirect = fixture({
    oidc: redirect("https://evil.example.test/x"),
  });
  await assert.rejects(call(evilRedirect), refused("JIRA_AUTH_LOGIN_FAILED"));
});

test("missing or unlisted Jira cookies refuse instead of returning a partial header", async () => {
  const cases = [
    { callback: redirect(LANDING, ["JSESSIONID=only; Path=/"]) },
    {
      callback: redirect(LANDING, [
        "JSESSIONID=only; Path=/",
        "JiraSDSamlssoLoginV2=synthetic-saml; Path=/",
      ]),
      landing: page("<html>board</html>"),
      start: redirect(LOGIN),
    },
    {
      callback: redirect(LANDING, [
        "JSESSIONID=bad value; Path=/",
        "JiraSDSamlssoLoginV2=synthetic-saml; Path=/",
      ]),
      landing: page("<html>board</html>", [
        "atlassian.xsrf.token=final-xsrf; Path=/",
      ]),
      start: redirect(LOGIN),
    },
  ];
  for (const [index, options] of cases.entries()) {
    const fx = fixture(options);
    await assert.rejects(
      call(fx),
      refused("JIRA_AUTH_LOGIN_FAILED"),
      String(index)
    );
  }
});

test("invalid settings refuse before any request is made", async () => {
  const variants = [
    { startUrl: "http://jira3.tcsbank.ru/secure/Dashboard.jspa" },
    { startUrl: "https://other.example.test/secure/Dashboard.jspa" },
    { startUrl: `${START}#fragment` },
    { idHubOrigins: ["http://idhub.example.test"] },
    { idHubOrigins: [`${IDP}/spa`] },
    { idHubOrigins: ["https://jira3.tcsbank.ru"] },
    { idHubOrigins: [IDP, IDP] },
    { idHubOrigins: [] },
    { apiBasePath: "auth" },
    { apiBasePath: "/auth/" },
    { apiBasePath: "/auth?x" },
    { apiBasePath: "/" },
    { loginPath: "spa/login" },
    { loginPath: "/spa/login?x=1" },
    { callbacks: ["https://idhub.example.test/plugins/servlet/samlsso/oidc"] },
    { landingPaths: ["https://other.example.test/secure/RapidBoard.jspa"] },
    { cookieNames: ["JSESSIONID", "unlisted"] },
    { cookieNames: ["JiraSDSamlssoLoginV2"] },
    { cookieNames: ["JSESSIONID", "JSESSIONID"] },
    { unknown: true },
    { schema: "t-jira-idhub/1" },
  ];
  for (const variant of variants) {
    let calls = 0;
    await assert.rejects(
      runLogin({
        account: "fixture",
        password: "synthetic-password",
        requestOtp: async () => "123456",
        settings: settings(variant),
        fetchImpl: async () => {
          calls++;
          throw Error("must not call");
        },
      }),
      refused("JIRA_AUTH_CONFIG")
    );
    assert.equal(calls, 0, JSON.stringify(variant));
  }
  assert.equal(parseIdHubSettings(settings()).schema, "t-jira-idhub/2");
  assert.ok(Object.isFrozen(parseIdHubSettings(settings())));
});

test("unexpected ID Hub response shapes refuse without leaking inputs", async () => {
  const cases = [
    { getState: respond("[]", "application/json") },
    { getState: respond("not json", "application/json") },
    { getState: respond("x".repeat(70000), "application/json") },
    { getState: json({ currentStep: 7 }) },
    { password: respond("unexpected", "text/plain", 500) },
    { password: respond("{", "application/json") },
    { totp: respond("[]", "application/json") },
  ];
  for (const options of cases) {
    const fx = fixture({ password: json(CHALLENGE), ...options });
    await assert.rejects(
      call(fx, { requestOtp: async () => "654321" }),
      (error) =>
        error.code === "JIRA_AUTH_LOGIN_FAILED" &&
        !error.message.includes("synthetic-password") &&
        !error.message.includes("654321")
    );
  }
});

test("cookie header keeps configured order and drops every unlisted cookie", () => {
  assert.equal(
    cookieHeader(COOKIES, [
      "JSESSIONID",
      "JiraSDSamlssoLoginV2",
      "atlassian.xsrf.token",
    ]),
    "JSESSIONID=synthetic-jsession; JiraSDSamlssoLoginV2=synthetic-saml; atlassian.xsrf.token=synthetic-xsrf"
  );
  assert.equal(
    cookieHeader(COOKIES, ["JSESSIONID"]),
    "JSESSIONID=synthetic-jsession"
  );
  assert.equal(cookieHeader([], ["JSESSIONID"]), null);
  assert.equal(cookieHeader(COOKIES, ["JSESSIONID", "unlisted"]), null);
});

test("transport failures classify timeout separately from network errors", async () => {
  const login = (fetchImpl) =>
    runLogin({
      account: "fixture",
      password: "synthetic-password",
      requestOtp: async () => "654321",
      settings: settings(),
      fetchImpl,
      timeoutMs: 1000,
      now: () => 0,
    });
  const nested = (cause) =>
    Object.assign(new TypeError("fetch failed"), { cause });
  const errors = [
    [
      Object.assign(new Error("timed out"), { name: "TimeoutError" }),
      "timeout",
    ],
    [Object.assign(new Error("aborted"), { name: "AbortError" }), "timeout"],
    [
      nested(
        Object.assign(new Error("nested timeout"), { name: "TimeoutError" })
      ),
      "timeout",
    ],
    [
      nested(
        Object.assign(new Error("connect timeout"), {
          code: "UND_ERR_CONNECT_TIMEOUT",
        })
      ),
      "timeout",
    ],
    [
      nested(
        Object.assign(new Error("headers timeout"), {
          code: "UND_ERR_HEADERS_TIMEOUT",
        })
      ),
      "timeout",
    ],
    [
      nested(
        Object.assign(new Error("body timeout"), {
          code: "UND_ERR_BODY_TIMEOUT",
        })
      ),
      "timeout",
    ],
    [new TypeError("fetch failed"), "request"],
    [Object.assign(new Error("reset"), { code: "ECONNRESET" }), "request"],
  ];
  for (const [error, reason] of errors) {
    await assert.rejects(
      login(async () => {
        throw error;
      }),
      (failure) =>
        refused("JIRA_AUTH_LOGIN_FAILED")(failure) &&
        failure.detail?.stage === "jira-redirect" &&
        failure.detail?.reason === reason
    );
  }
  for (const [error, reason] of errors) {
    await assert.rejects(
      login(async (input, init = {}) => {
        const url = new URL(String(input));
        if (url.href === START && (init.method ?? "GET") === "GET")
          return redirect(LOGIN);
        if (url.href === LOGIN) return page("<html>login</html>");
        return {
          status: 200,
          headers: new Headers({ "content-type": "application/json" }),
          body: {
            getReader: () => ({
              read: async () => {
                throw error;
              },
              cancel: async () => {},
            }),
          },
        };
      }),
      (failure) =>
        refused("JIRA_AUTH_LOGIN_FAILED")(failure) &&
        failure.detail?.stage === "idhub-state" &&
        failure.detail?.reason === reason
    );
  }
  const cyclic = new TypeError("fetch failed");
  cyclic.cause = cyclic;
  await assert.rejects(
    login(async () => {
      throw cyclic;
    }),
    (failure) =>
      refused("JIRA_AUTH_LOGIN_FAILED")(failure) &&
      failure.detail?.reason === "request"
  );
});

test("provider child delivers descriptors and refuses oversized settings", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "idhub-provider-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs"),
    password = join(dir, "password.txt");
  writeFileSync(password, "synthetic-password\n");
  writeFileSync(
    adapter,
    `export async function login({account,password,requestOtp,settings}) {
    if (account !== 'fixture' || password !== 'synthetic-password') throw Error(password);
    if (settings?.marker !== 'fixture') throw Error('settings');
    return {cookie:'JSESSIONID=synthetic'};
  }`
  );
  const config = {
    account: "fixture",
    adapter,
    password,
    sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
  };
  const value = await runProvider(
    { ...config, settings: { marker: "fixture" } },
    async () => "123456",
    { timeoutMs: 5000 }
  );
  assert.equal(value.cookie, "JSESSIONID=synthetic");
  await assert.rejects(
    runProvider(
      { ...config, settings: { blob: "x".repeat(20000) } },
      async () => "123456",
      { timeoutMs: 5000 }
    ),
    refused("JIRA_AUTH_LOGIN_FAILED")
  );
});
