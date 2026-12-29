// Bounded login-stage diagnostics: a synthetic early failure must name its
// stage, and no hostile IPC or provider field may ever reach the receipt.
import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import { createHash } from "node:crypto";
import { join } from "node:path";
import { tmpdir } from "node:os";
import {
  AUTH_STAGES,
  AUTH_REASONS,
  ManagedAuthError,
  authDiagnostic,
  authErrorFields,
  createSessionManager,
} from "../../scripts/t-jira-auth-core.mjs";
import { runLogin } from "../../scripts/t-jira-auth-idhub.mjs";
import {
  failureDetail,
  runProvider,
} from "../../scripts/t-jira-auth-provider.mjs";

const IDP = "https://idhub.example.test";
const START =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const CALLBACK = "https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc";
const LANDING =
  "https://jira3.tcsbank.ru/secure/RapidBoard.jspa?rapidView=42&selectedIssue=LEL-1";
const OIDC = `${IDP}/auth/oidc/authorize?token=query-marker`;
const LOGIN = `${IDP}/spa/login?returnUrl=${encodeURIComponent(OIDC)}`;
const PASSWORD = "synthetic-password-marker";
const OTP = "654321";
const FORM =
  `<html><body><form method="post" action="${CALLBACK}">` +
  '<input type="hidden" name="code" value="code-1"/>' +
  '<input type="hidden" name="state" value="fixture-state"/>' +
  "</form></body></html>";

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
const respond = (body, type, status, cookies = []) =>
  new Response(body, {
    status,
    headers: [["content-type", type], ...cookies.map((c) => ["set-cookie", c])],
  });
const json = (value) => respond(JSON.stringify(value), "application/json", 200);
const page = (html) => respond(html, "text/html", 200);
const redirect = (location, cookies = []) =>
  new Response(null, {
    status: 302,
    headers: [["location", location], ...cookies.map((c) => ["set-cookie", c])],
  });
const SIGNED_IN = [
  "JSESSIONID=final-session; Path=/",
  "JiraSDSamlssoLoginV2=final-saml; Path=/",
  "atlassian.xsrf.token=final-xsrf; Path=/",
];
// Synthetic first-party responses only: no network, browser, file or login.
function fixture(over = {}) {
  const calls = [];
  let started = false;
  const routes = {
    start: () => redirect(LOGIN),
    login: () => page("<html>login</html>"),
    getState: () =>
      json({
        currentStep: "LoginPassword",
        actions: ["EnterPassword"],
        loginStateId: "state-1",
      }),
    password: () => json({ currentStep: "Complete", redirectUrl: OIDC }),
    totp: () => json({ currentStep: "Complete", redirectUrl: OIDC }),
    oidc: () => page(FORM),
    callback: () => redirect(LANDING, SIGNED_IN),
    landing: () => page("<html>board</html>"),
    ...over,
  };
  // The Jira start URL and the landing page are the same board path, so the
  // first visit is the start and every later one is the landing.
  const route = (method, url, body) => {
    const post = method === "POST";
    if (!post && url.href === START && !started) {
      started = true;
      return "start";
    }
    if (!post && url.href === LOGIN) return "login";
    if (post && url.pathname === "/auth/api/login/get-state") return "getState";
    if (post && url.pathname === "/auth/api/login/request")
      return JSON.parse(body).action === "EnterTotp" ? "totp" : "password";
    if (!post && url.href === OIDC) return "oidc";
    if (post && url.href === CALLBACK) return "callback";
    if (!post && url.href === LANDING) return "landing";
    return null;
  };
  const fetchImpl = async (input, init = {}) => {
    const url = new URL(String(input));
    const method = init.method ?? "GET";
    calls.push({ url: url.href, method });
    const key = route(
      method,
      url,
      init.body === undefined ? undefined : String(init.body)
    );
    if (!key) return respond("not found", "text/plain", 404);
    return typeof routes[key] === "function"
      ? routes[key](url, init)
      : routes[key];
  };
  return { calls, fetchImpl };
}
const login = (fx, extra = {}) =>
  runLogin({
    account: "fixture",
    password: PASSWORD,
    requestOtp: extra.requestOtp ?? (async () => OTP),
    settings: settings(extra.settings),
    fetchImpl: fx.fetchImpl,
    timeoutMs: 1000,
    now: () => 0,
  });
async function refused(promise) {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  assert.fail("the synthetic login was expected to refuse");
}

test("a synthetic early failure names its stage and never leaks its inputs", async () => {
  const cases = [
    {
      name: "foreign Jira redirect",
      options: { start: () => redirect("https://evil.example.test/spa/login") },
      detail: { stage: "jira-redirect", reason: "redirect" },
    },
    {
      name: "non-200 login page",
      options: { start: () => respond("busy", "text/html", 503) },
      detail: { stage: "jira-redirect", reason: "http-status", status: 503 },
    },
    {
      name: "ID Hub refused get-state",
      options: { getState: () => respond("{}", "application/json", 403) },
      detail: { stage: "idhub-state", reason: "http-status", status: 403 },
    },
    {
      name: "refused password step",
      options: {
        password: () =>
          json({ currentStep: "LoginPassword", errorCode: "wrong" }),
      },
      detail: { stage: "idhub-password", reason: "step" },
    },
    {
      name: "OTP was never provided",
      options: {
        password: () =>
          json({
            currentStep: "Totp",
            actions: ["EnterTotp"],
            loginStateId: "state-2",
          }),
      },
      detail: { stage: "otp-request", reason: "otp" },
      requestOtp: async () => {
        throw Error("cancelled");
      },
    },
    {
      name: "malformed OIDC form_post",
      options: {
        oidc: () =>
          page(
            `<form method="post" action="${CALLBACK}"><input type="text" name="c" value="v"/></form>`
          ),
      },
      detail: { stage: "form-post", reason: "form" },
    },
    {
      name: "missing Jira cookies",
      options: {
        callback: () => redirect(LANDING, ["JSESSIONID=only; Path=/"]),
      },
      detail: { stage: "cookies", reason: "cookies" },
    },
  ];
  for (const item of cases) {
    const fx = fixture(item.options);
    const error = await refused(login(fx, { requestOtp: item.requestOtp }));
    assert.equal(error.code, "JIRA_AUTH_LOGIN_FAILED", item.name);
    // The provider's raw detail is normalized exactly as the IPC boundary and
    // the core normalize it: only allowlisted keys and values survive.
    assert.deepEqual(authDiagnostic(error.detail), item.detail, item.name);
    const text = JSON.stringify({ ...error.detail, message: error.message });
    for (const leaked of [
      PASSWORD,
      OTP,
      "final-session",
      "query-marker",
      "evil.example.test",
      START,
    ])
      assert.ok(!text.includes(leaked), `${item.name} leaked ${leaked}`);
  }
});

test("the shipped provider only names allowlisted stages", () => {
  const source = readFileSync(
    new URL("../../scripts/t-jira-auth-idhub.mjs", import.meta.url),
    "utf8"
  );
  const named = [...source.matchAll(/phase\("([a-z-]+)"\)/g)].map((m) => m[1]);
  assert.ok(named.length >= 9);
  for (const stage of named) assert.ok(AUTH_STAGES.includes(stage), stage);
  assert.deepEqual([...new Set(named)].sort(), [
    "cookies",
    "form-post",
    "handoff",
    "handoff-follow",
    "handoff-reentry",
    "idhub-password",
    "idhub-state",
    "jira-callback",
    "jira-landing",
    "jira-redirect",
    "otp-action",
    "otp-request",
    "reentry",
    "wiki-read",
  ]);
  // A sendable detail is always stage + allowlisted reason.
  for (const stage of AUTH_STAGES)
    assert.ok(authDiagnostic({ stage, reason: "response" }));
});

test("a failure message is accepted only in the exact bounded shape", () => {
  const valid = failureDetail({
    type: "failure",
    diagnostic: { stage: "jira-redirect", reason: "redirect" },
  });
  assert.deepEqual(valid, { stage: "jira-redirect", reason: "redirect" });
  assert.ok(Object.isFrozen(valid));
  assert.deepEqual(
    failureDetail({
      type: "failure",
      diagnostic: { stage: "form-post", reason: "from", status: 404 },
    }),
    null
  );
  const hostile = [
    null,
    [],
    "failure",
    { type: "failure" },
    { type: "result", diagnostic: { stage: "form-post", reason: "form" } },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "form" },
      url: START,
    },
    {
      type: "failure",
      diagnostic: {
        stage: "form-post",
        reason: "form",
        cookie: "JSESSIONID=x",
      },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "form", account: "fixture" },
    },
    {
      type: "failure",
      diagnostic: {
        stage: "form-post",
        reason: "form",
        message: "server said no",
      },
    },
    { type: "failure", diagnostic: { stage: START, reason: "redirect" } },
    { type: "failure", diagnostic: { stage: "post", reason: "redirect" } },
    {
      type: "failure",
      diagnostic: { stage: "constructor", reason: "redirect" },
    },
    { type: "failure", diagnostic: { stage: "form-post", reason: "boom" } },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", status: "403" },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", status: 200.5 },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", status: 99 },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", status: 600 },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", status: -1 },
    },
    {
      type: "failure",
      diagnostic: [{ stage: "form-post", reason: "redirect" }],
    },
    { type: "failure", diagnostic: { stage: "form-post" } },
    {
      type: "failure",
      diagnostic: { stage: " form-post", reason: "redirect" },
    },
    {
      type: "failure",
      diagnostic: { stage: "form-post", reason: "redirect", stage2: "x" },
    },
  ];
  for (const message of hostile)
    assert.equal(failureDetail(message), null, JSON.stringify(message));
});

test("malformed or foreign diagnostics stay generic across the real child IPC", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-stage-ipc-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs");
  const password = join(dir, "password.txt");
  writeFileSync(password, `${PASSWORD}\n`);
  const config = () => ({
    account: "fixture",
    adapter,
    password,
    sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
  });
  const install = (body) => writeFileSync(adapter, body);

  install(`export async function login() {
    const error = new Error("server said secret");
    error.detail = { stage: "otp-request", reason: "otp" };
    throw error;
  }`);
  const reported = await refused(
    runProvider(config(), async () => OTP, { timeoutMs: 5000 })
  );
  assert.equal(reported.code, "JIRA_AUTH_LOGIN_FAILED");
  assert.equal(reported.stage, "otp-request");
  assert.equal(reported.reason, "otp");
  assert.ok(!JSON.stringify(authErrorFields(reported)).includes("secret"));
  assert.ok(!reported.message.includes("secret"));

  for (const detail of [
    `{ stage: "otp-request", reason: "otp", url: "${START}" }`,
    `{ stage: "${START}", reason: "otp" }`,
    `{ stage: "otp-request", reason: "server said secret" }`,
    `{ stage: "otp-request", reason: "otp", status: "403" }`,
    `"otp-request"`,
  ]) {
    install(`export async function login() {
      const error = new Error("server said secret");
      error.detail = ${detail};
      throw error;
    }`);
    const generic = await refused(
      runProvider(config(), async () => OTP, { timeoutMs: 5000 })
    );
    assert.equal(generic.code, "JIRA_AUTH_LOGIN_FAILED");
    assert.equal(generic.stage, undefined, detail);
    assert.deepEqual(authErrorFields(generic), {}, detail);
    assert.ok(!JSON.stringify(generic).includes("secret"), detail);
  }

  install(
    'export async function login() { throw new Error("server said secret"); }'
  );
  const bare = await refused(
    runProvider(config(), async () => OTP, { timeoutMs: 5000 })
  );
  assert.deepEqual(authErrorFields(bare), {});
  assert.ok(!JSON.stringify(bare).includes("secret"));
});

test("the core keeps a validated provider stage and drops any extra field", async () => {
  const vault = {
    load: () => null,
    save: () => {},
    clear: () => {},
    invalidate: () => {},
    exclusive: (fn) => fn(),
  };
  const manager = (provider) =>
    createSessionManager({
      vault,
      epoch: () => "worker",
      binding: "fixture",
      account: "fixture",
      provider,
      verify: async () => true,
    });
  const kept = await refused(
    manager(async () => {
      throw new ManagedAuthError("JIRA_AUTH_LOGIN_FAILED", "generic", {
        stage: "otp-action",
        reason: "step",
      });
    }).login()
  );
  assert.equal(kept.code, "JIRA_AUTH_LOGIN_FAILED");
  assert.deepEqual(authErrorFields(kept), {
    stage: "otp-action",
    reason: "step",
  });

  for (const detail of [
    {
      stage: "otp-action",
      reason: "step",
      cookie: "JSESSIONID=synthetic-secret",
    },
    { stage: "otp-action", reason: "step", body: "synthetic-secret" },
    { stage: "otp-action", reason: "synthetic-secret" },
    { stage: "synthetic-secret", reason: "step" },
  ]) {
    const generic = await refused(
      manager(async () => {
        const error = new Error("synthetic-secret");
        error.detail = detail;
        throw error;
      }).login()
    );
    assert.deepEqual(authErrorFields(generic), {}, JSON.stringify(detail));
    assert.ok(!JSON.stringify(generic).includes("synthetic-secret"));
  }

  const unproved = await refused(
    createSessionManager({
      vault,
      epoch: () => "worker",
      binding: "fixture",
      account: "fixture",
      provider: async () => ({ cookie: "JSESSIONID=synthetic-secret" }),
      verify: async () => false,
    }).login()
  );
  assert.equal(unproved.code, "JIRA_AUTH_REQUIRED");
  assert.deepEqual(authErrorFields(unproved), {
    stage: "proof",
    reason: "verify",
  });
});

test("provider timeout preserves the current login stage or OTP wait", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-stage-timeout-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs");
  const password = join(dir, "password.txt");
  writeFileSync(password, `${PASSWORD}\n`);
  const config = () => ({
    account: "fixture",
    adapter,
    password,
    sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
  });
  const timedOut = async (body, requestOtp) => {
    writeFileSync(adapter, body);
    // Allow cold child startup and module import under a loaded suite; the
    // timeout must fire only after the adapter has begun login.
    return refused(runProvider(config(), requestOtp, { timeoutMs: 2500 }));
  };
  const staged = await timedOut(
    `export async function login({ reportStage }) {
      reportStage("idhub-state");
      return new Promise(() => {});
    }`,
    async () => OTP
  );
  assert.deepEqual(authErrorFields(staged), {
    stage: "idhub-state",
    reason: "timeout",
  });
  const fallback = await timedOut(
    "export async function login() { return new Promise(() => {}); }",
    async () => OTP
  );
  assert.deepEqual(authErrorFields(fallback), {
    stage: "jira-redirect",
    reason: "timeout",
  });
  const waiting = await timedOut(
    `export async function login({ requestOtp }) {
      await requestOtp();
      return new Promise(() => {});
    }`,
    () => new Promise(() => {})
  );
  assert.deepEqual(authErrorFields(waiting), {
    stage: "otp-request",
    reason: "timeout",
  });
});
