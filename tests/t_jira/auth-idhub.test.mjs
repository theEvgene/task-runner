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

const START =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const LOGIN =
  "https://idhub.example.test/Auth/Login?state=fixture&client_id=fixture";
const CHALLENGE = "https://idhub.example.test/Auth/Otp?state=fixture";
const CALLBACK = "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc";
const LANDING =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const COOKIES = [
  {
    name: "JSESSIONID",
    value: "synthetic-jsession",
    domain: "jira3.tcsbank.ru",
    path: "/",
  },
  {
    name: "JiraSDSamlssoLoginV2",
    value: "synthetic-saml",
    domain: "jira3.tcsbank.ru",
    path: "/",
  },
  {
    name: "atlassian.xsrf.token",
    value: "synthetic-xsrf",
    domain: ".tcsbank.ru",
    path: "/",
  },
  {
    name: "unlisted",
    value: "must-not-appear",
    domain: "jira3.tcsbank.ru",
    path: "/",
  },
];
const settings = (extra = {}) => ({
  schema: "t-jira-idhub/1",
  startUrl: START,
  idHubOrigins: ["https://idhub.example.test"],
  loginPage: {
    pathname: "/Auth/Login",
    account: { selector: "#username" },
    password: { selector: "#password" },
    submit: { selector: "#login" },
  },
  challengePage: {
    pathname: "/Auth/Otp",
    code: { selector: "#code" },
    submit: { selector: "#otp" },
  },
  callbacks: [CALLBACK],
  landingPaths: ["https://jira3.tcsbank.ru/secure/RapidBoard.jspa"],
  cookieNames: ["JSESSIONID", "JiraSDSamlssoLoginV2", "atlassian.xsrf.token"],
  ...extra,
});
// Scripted local browser interface: no real Edge, Playwright, network or files.
function browser({
  afterLogin = "challenge",
  landingUrl = LANDING,
  callback = true,
  cookies = COOKIES,
  loginUrl = LOGIN,
  loginFields = ["#username", "#password", "#login"],
  loginCounts = {},
  challengeUrl = CHALLENGE,
} = {}) {
  const state = {
    now: 0,
    url: "",
    fills: [],
    clicks: [],
    gotos: [],
    closed: 0,
    listeners: new Map(),
    fields: new Map(),
  };
  const set = (url, fields, counts = {}) => {
    state.url = url;
    state.fields = new Map(fields.map((item) => [item, counts[item] ?? 1]));
  };
  const emit = (url) => {
    for (const fn of state.listeners.get("request") ?? []) fn({ url });
  };
  const page = {
    async goto(url) {
      state.gotos.push(url);
      set(loginUrl, loginFields, loginCounts);
    },
    url: () => state.url,
    on(event, fn) {
      if (!state.listeners.has(event)) state.listeners.set(event, []);
      state.listeners.get(event).push(fn);
    },
    async waitForTimeout(ms) {
      state.now += ms;
    },
    locator(item) {
      return {
        async count() {
          return state.fields.get(item) ?? 0;
        },
        async isVisible() {
          return (state.fields.get(item) ?? 0) === 1;
        },
        async fill(value) {
          state.fills.push([item, value]);
        },
        async click() {
          state.clicks.push(item);
          if (item === "#login") {
            if (afterLogin === "challenge")
              set(challengeUrl, ["#code", "#otp"]);
            else {
              if (callback) emit(CALLBACK);
              set(landingUrl, []);
            }
          } else if (item === "#otp") {
            if (callback) emit(CALLBACK);
            set(landingUrl, []);
          }
        },
      };
    },
  };
  return {
    state,
    createSession: async () => ({
      page,
      cookies: async () => cookies,
      close: async () => {
        state.closed++;
      },
    }),
  };
}
const call = (h, extra = {}) =>
  runLogin({
    account: "fixture",
    password: "synthetic-password",
    requestOtp: extra.requestOtp ?? (async () => "123456"),
    settings: settings(extra.settings),
    createSession: h.createSession,
    timeoutMs: 1000,
    pollMs: 250,
    now: () => h.state.now,
  });
const refused = (code) => (error) => error?.code === code;

test("full happy path: descriptors verified, hidden code used, only Jira cookies returned", async () => {
  const h = browser();
  let prompts = 0;
  const result = await call(h, {
    requestOtp: async () => {
      prompts++;
      return "654321";
    },
  });
  assert.deepEqual(result, {
    cookie:
      "JSESSIONID=synthetic-jsession; JiraSDSamlssoLoginV2=synthetic-saml; atlassian.xsrf.token=synthetic-xsrf",
  });
  assert.deepEqual(h.state.fills, [
    ["#username", "fixture"],
    ["#password", "synthetic-password"],
    ["#code", "654321"],
  ]);
  assert.deepEqual(h.state.gotos, [START]);
  assert.equal(prompts, 1);
  assert.equal(h.state.closed, 1);
  assert.ok(!JSON.stringify(result).includes("synthetic-password"));
  assert.ok(!JSON.stringify(result).includes("654321"));
});

test("code-free flow needs no OTP prompt", async () => {
  const h = browser({ afterLogin: "callback" });
  let prompts = 0;
  const result = await call(h, {
    requestOtp: async () => {
      prompts++;
      return "123456";
    },
  });
  assert.equal(prompts, 0);
  assert.ok(result.cookie.startsWith("JSESSIONID=synthetic-jsession"));
});

test("profile without a challenge descriptor never prompts and still requires callback plus landing", async () => {
  const { challengePage, ...noChallenge } = settings();
  const h = browser({ afterLogin: "callback" });
  let prompts = 0;
  const result = await runLogin({
    account: "fixture",
    password: "synthetic-password",
    requestOtp: async () => {
      prompts++;
      return "123456";
    },
    settings: noChallenge,
    createSession: h.createSession,
    timeoutMs: 1000,
    pollMs: 250,
    now: () => h.state.now,
  });
  assert.equal(prompts, 0);
  assert.ok(result.cookie.includes("JSESSIONID=synthetic-jsession"));
});

test("unverified origin, path or field descriptor never receives account, password or code", async () => {
  for (const options of [
    { loginUrl: "https://evil.example.test/Auth/Login" },
    { loginUrl: "https://idhub.example.test/Auth/Other" },
    { loginFields: ["#username", "#login"] },
    { loginCounts: { "#password": 2 } },
  ]) {
    const h = browser(options);
    await assert.rejects(call(h), refused("JIRA_AUTH_LOGIN_FAILED"));
    assert.deepEqual(h.state.fills, [], JSON.stringify(options));
    assert.equal(h.state.closed, 1);
  }
});

test("challenge page mismatch never prompts for or types the one-time code", async () => {
  const h = browser({ challengeUrl: "https://evil.example.test/Auth/Otp" });
  let prompts = 0;
  await assert.rejects(
    call(h, {
      requestOtp: async () => {
        prompts++;
        return "123456";
      },
    }),
    refused("JIRA_AUTH_LOGIN_FAILED")
  );
  assert.equal(prompts, 0);
  assert.deepEqual(
    h.state.fills.map(([selector]) => selector),
    ["#username", "#password"]
  );
});

test("invalid one-time code is never typed", async () => {
  const h = browser();
  await assert.rejects(
    call(h, { requestOtp: async () => "12ab" }),
    refused("JIRA_AUTH_LOGIN_FAILED")
  );
  assert.deepEqual(
    h.state.fills.map(([selector]) => selector),
    ["#username", "#password"]
  );
  assert.equal(h.state.closed, 1);
});

test("callback and landing are both required; the callback is never constructed", async () => {
  for (const options of [
    { callback: false },
    { landingUrl: "https://jira3.tcsbank.ru/secure/Other.jspa" },
    { landingUrl: "https://other.example.test/secure/RapidBoard.jspa" },
  ]) {
    const h = browser(options);
    await assert.rejects(call(h), refused("JIRA_AUTH_LOGIN_FAILED"));
    assert.deepEqual(h.state.gotos, [START]);
    assert.equal(h.state.closed, 1);
  }
});

test("missing or foreign Jira cookies refuse instead of returning a partial header", async () => {
  for (const cookies of [
    COOKIES.filter((cookie) => cookie.name !== "JSESSIONID"),
    COOKIES.filter((cookie) => cookie.name !== "JiraSDSamlssoLoginV2"),
    COOKIES.map((cookie) =>
      cookie.name === "JSESSIONID"
        ? { ...cookie, domain: "evil.example.test" }
        : cookie
    ),
    COOKIES.map((cookie) =>
      cookie.name === "JSESSIONID"
        ? { ...cookie, value: "bad value;inject" }
        : cookie
    ),
  ]) {
    const h = browser({ cookies });
    await assert.rejects(call(h), refused("JIRA_AUTH_LOGIN_FAILED"));
    assert.equal(h.state.closed, 1);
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

test("invalid settings refuse before any browser session is created", async () => {
  const variants = [
    {
      ...settings(),
      startUrl: "http://jira3.tcsbank.ru/secure/Dashboard.jspa",
    },
    {
      ...settings(),
      startUrl: "https://other.example.test/secure/Dashboard.jspa",
    },
    { ...settings(), startUrl: START + "#fragment" },
    { ...settings(), idHubOrigins: ["http://idhub.example.test"] },
    { ...settings(), idHubOrigins: ["https://idhub.example.test/Auth/Login"] },
    { ...settings(), idHubOrigins: ["https://jira3.tcsbank.ru"] },
    {
      ...settings(),
      idHubOrigins: [
        "https://idhub.example.test",
        "https://idhub.example.test",
      ],
    },
    {
      ...settings(),
      loginPage: { ...settings().loginPage, account: { selector: "" } },
    },
    {
      ...settings(),
      loginPage: { ...settings().loginPage, submit: { selector: "#a\u0000b" } },
    },
    {
      ...settings(),
      loginPage: { ...settings().loginPage, extra: { selector: "#x" } },
    },
    {
      ...settings(),
      challengePage: {
        pathname: "/Auth/Otp",
        code: { selector: "#code" },
        submit: { selector: "#otp" },
        extra: 1,
      },
    },
    {
      ...settings(),
      callbacks: ["https://idhub.example.test/plugins/servlet/samlsso/oidc"],
    },
    {
      ...settings(),
      landingPaths: ["https://other.example.test/secure/RapidBoard.jspa"],
    },
    { ...settings(), cookieNames: ["JSESSIONID", "unlisted"] },
    { ...settings(), cookieNames: ["JiraSDSamlssoLoginV2"] },
    { ...settings(), cookieNames: ["JSESSIONID", "JSESSIONID"] },
    { ...settings(), unknown: true },
    { ...settings(), schema: "t-jira-idhub/0" },
  ];
  for (const variant of variants) {
    let launched = 0;
    await assert.rejects(
      runLogin({
        account: "fixture",
        password: "synthetic-password",
        requestOtp: async () => "123456",
        settings: variant,
        createSession: async () => {
          launched++;
          throw Error("must not launch");
        },
      }),
      refused("JIRA_AUTH_CONFIG")
    );
    assert.equal(launched, 0);
  }
  assert.equal(parseIdHubSettings(settings()).schema, "t-jira-idhub/1");
  assert.ok(Object.isFrozen(parseIdHubSettings(settings())));
});

test("browser failure closes the session and never leaks inputs in the error", async () => {
  const h = browser();
  const broken = async () => ({
    page: {
      ...h.state,
      url: () => LOGIN,
      on() {},
      goto: async () => {
        throw Error("synthetic-password 654321");
      },
      waitForTimeout: async (ms) => {
        h.state.now += ms;
      },
      locator: () => ({ count: async () => 0, isVisible: async () => false }),
    },
    cookies: async () => COOKIES,
    close: async () => {
      h.state.closed++;
    },
  });
  await assert.rejects(
    runLogin({
      account: "fixture",
      password: "synthetic-password",
      requestOtp: async () => "654321",
      settings: settings(),
      createSession: broken,
      timeoutMs: 1000,
      pollMs: 250,
      now: () => h.state.now,
    }),
    (error) =>
      error.code === "JIRA_AUTH_LOGIN_FAILED" &&
      !error.message.includes("synthetic-password") &&
      !error.message.includes("654321")
  );
  assert.equal(h.state.closed, 1);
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
