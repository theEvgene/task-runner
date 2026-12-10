// Reviewed local ID Hub provider for the opt-in managed Jira login.
// Copy this single file into the owner-protected local profile, pin its SHA-256
// there, and install the pinned playwright-core beside the copy. It drives the
// installed Microsoft Edge channel only: no existing browser profile, no
// persistent context, no storage export, no trace/video/screenshot/download and
// no credential, OTP or cookie output. Values not observed during the approved
// Lenovo flow are required per-install inputs and are never guessed here.
const SCHEMA = "t-jira-idhub/1";
const JIRA_ORIGIN = "https://jira3.tcsbank.ru";
// Only cookie names observed for the Jira context may cross the provider boundary.
const COOKIE_NAMES = new Set([
  "JSESSIONID",
  "JiraSDSamlssoLoginV2",
  "atlassian.xsrf.token",
]);
const SELECTOR = /^[^\u0000-\u001f\u007f]{1,400}$/;
const ACCOUNT = /^[a-z0-9._@-]{1,200}$/i;
const CODE = /^\d{6,10}$/;

export class IdHubError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "IdHubError";
    this.code = code;
  }
}
const fail = (code, message) => {
  throw new IdHubError(code, message);
};
const configFail = () =>
  fail("JIRA_AUTH_CONFIG", "Configure explicit ID Hub login descriptors");
const loginFail = (message = "Local ID Hub login did not complete") =>
  fail("JIRA_AUTH_LOGIN_FAILED", message);
const isRecord = (value) =>
  !!value && typeof value === "object" && !Array.isArray(value);
function exactKeys(value, required, optional = []) {
  if (!isRecord(value)) return false;
  const keys = Object.keys(value).sort();
  const allowed = [...required, ...optional].sort();
  return (
    required.every((key) => keys.includes(key)) &&
    keys.every((key) => allowed.includes(key))
  );
}
function absoluteUrl(text) {
  if (typeof text !== "string" || text.length > 2048) configFail();
  let url;
  try {
    url = new URL(text);
  } catch {
    configFail();
  }
  if (url.protocol !== "https:" || url.username || url.password) configFail();
  return url;
}
function pathname(value) {
  if (
    typeof value !== "string" ||
    value.length > 300 ||
    !/^\/[^?#\s]*$/.test(value)
  )
    configFail();
  return value;
}
function selector(value) {
  if (typeof value !== "string" || !SELECTOR.test(value)) configFail();
  return value;
}
function field(value, key) {
  if (!exactKeys(value, [key])) configFail();
  return { selector: selector(value[key]) };
}
function pageSpec(value, keys) {
  if (!exactKeys(value, ["pathname", ...keys])) configFail();
  const spec = { pathname: pathname(value.pathname) };
  for (const key of keys) spec[key] = field(value[key], "selector");
  return Object.freeze(spec);
}
function exactJiraUrl(value) {
  const url = absoluteUrl(value);
  if (url.origin !== JIRA_ORIGIN || url.search || url.hash) configFail();
  return url.origin + url.pathname;
}
// The profile is an explicit per-install contract. Unknown keys, foreign
// origins, guessed-looking loose values and non-observed cookie names refuse.
export function parseIdHubSettings(value) {
  if (
    !exactKeys(
      value,
      [
        "schema",
        "startUrl",
        "idHubOrigins",
        "loginPage",
        "callbacks",
        "landingPaths",
        "cookieNames",
      ],
      ["challengePage"]
    ) ||
    value.schema !== SCHEMA
  )
    configFail();
  const start = absoluteUrl(value.startUrl);
  if (start.origin !== JIRA_ORIGIN || start.hash) configFail();
  if (
    !Array.isArray(value.idHubOrigins) ||
    !value.idHubOrigins.length ||
    value.idHubOrigins.length > 4
  )
    configFail();
  const origins = value.idHubOrigins.map((text) => {
    const url = absoluteUrl(text);
    if (url.origin !== text || url.origin === JIRA_ORIGIN) configFail();
    return url.origin;
  });
  if (new Set(origins).size !== origins.length) configFail();
  const loginPage = pageSpec(value.loginPage, [
    "account",
    "password",
    "submit",
  ]);
  const challengePage =
    value.challengePage === undefined
      ? undefined
      : pageSpec(value.challengePage, ["code", "submit"]);
  for (const [list, limit] of [
    [value.callbacks, 4],
    [value.landingPaths, 8],
  ]) {
    if (!Array.isArray(list) || !list.length || list.length > limit)
      configFail();
  }
  const callbacks = value.callbacks.map(exactJiraUrl);
  const landingPaths = value.landingPaths.map(exactJiraUrl);
  if (
    new Set(callbacks).size !== callbacks.length ||
    new Set(landingPaths).size !== landingPaths.length
  )
    configFail();
  const names = value.cookieNames;
  if (
    !Array.isArray(names) ||
    !names.length ||
    names.length > COOKIE_NAMES.size ||
    !names.every(
      (name) => typeof name === "string" && COOKIE_NAMES.has(name)
    ) ||
    new Set(names).size !== names.length ||
    !names.includes("JSESSIONID")
  )
    configFail();
  return Object.freeze({
    schema: SCHEMA,
    startUrl: start.href,
    idHubOrigins: Object.freeze(origins),
    loginPage,
    ...(challengePage ? { challengePage } : {}),
    callbacks: Object.freeze(callbacks),
    landingPaths: Object.freeze(landingPaths),
    cookieNames: Object.freeze([...names]),
  });
}
// Exact https origin+pathname only. Query and state are preserved by the
// browser and never rebuilt, compared or replayed by this module.
export function pageMatch(url, spec, origins) {
  try {
    const parsed = new URL(url);
    return (
      parsed.protocol === "https:" &&
      origins.includes(parsed.origin) &&
      parsed.pathname === spec.pathname
    );
  } catch {
    return false;
  }
}
export function urlMatch(url, exact) {
  try {
    const parsed = new URL(url);
    return (
      parsed.protocol === "https:" &&
      exact.includes(parsed.origin + parsed.pathname)
    );
  } catch {
    return false;
  }
}
function cookieApplies(domain, host) {
  if (typeof domain !== "string") return false;
  const lower = domain.toLowerCase();
  return lower === host || (lower.startsWith(".") && host.endsWith(lower));
}
// Only the canonical Jira host context, only the configured observed names,
// all of them required. XSRF token/header mapping is intentionally not guessed:
// callers receive the cookie header and nothing else.
export function cookieHeader(cookies, names, origin = JIRA_ORIGIN) {
  const host = new URL(origin).hostname.toLowerCase();
  const picked = new Map();
  for (const cookie of Array.isArray(cookies) ? cookies : []) {
    if (
      !isRecord(cookie) ||
      !names.includes(cookie.name) ||
      !COOKIE_NAMES.has(cookie.name) ||
      !cookieApplies(cookie.domain, host)
    )
      continue;
    if (
      typeof cookie.value !== "string" ||
      !/^[\x21-\x7e]*$/.test(cookie.value) ||
      cookie.value.length > 4096
    )
      return null;
    picked.set(cookie.name, cookie.value);
  }
  if (!names.every((name) => picked.has(name))) return null;
  return names.map((name) => `${name}=${picked.get(name)}`).join("; ");
}
async function playwrightSession(timeoutMs) {
  let chromium;
  try {
    ({ chromium } = await import("playwright-core"));
  } catch {
    configFail();
  }
  let browser;
  try {
    // launch() + newContext() is nonpersistent: no user data dir, no installed
    // profile, no storage state and no download/trace/video option is enabled.
    browser = await chromium.launch({
      channel: "msedge",
      headless: false,
      timeout: timeoutMs,
      args: [
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-extensions",
      ],
    });
  } catch {
    configFail();
  }
  try {
    const context = await browser.newContext({ acceptDownloads: false });
    const page = await context.newPage();
    page.setDefaultTimeout(timeoutMs);
    page.setDefaultNavigationTimeout(timeoutMs);
    return {
      page,
      cookies: () => context.cookies(),
      close: () => browser.close(),
    };
  } catch {
    try {
      await browser.close();
    } catch {}
    loginFail("Open a clean local browser context");
  }
}
async function visible(page, selectors) {
  try {
    for (const item of selectors) {
      const locator = page.locator(item);
      if ((await locator.count()) !== 1 || !(await locator.isVisible()))
        return false;
    }
    return true;
  } catch {
    return false;
  }
}
async function type(page, item, value) {
  try {
    await page.locator(item).fill(value);
  } catch {
    loginFail();
  }
}
async function press(page, item) {
  try {
    await page.locator(item).click();
  } catch {
    loginFail();
  }
}
async function waitFor(page, predicate, { now, deadline, pollMs }) {
  for (;;) {
    if (await predicate()) return true;
    if (now() >= deadline) return false;
    await page.waitForTimeout(pollMs);
  }
}
const challengeReady = (page, spec, origins) => async () =>
  pageMatch(page.url(), spec, origins) &&
  visible(page, [spec.code.selector, spec.submit.selector]);
export async function runLogin({
  account,
  password,
  requestOtp,
  settings,
  createSession = playwrightSession,
  timeoutMs = 180000,
  pollMs = 250,
  now = Date.now,
} = {}) {
  if (
    typeof account !== "string" ||
    !ACCOUNT.test(account) ||
    typeof password !== "string" ||
    !password ||
    password.length > 16384 ||
    /[\r\n\0]/.test(password) ||
    typeof requestOtp !== "function" ||
    !Number.isSafeInteger(timeoutMs) ||
    timeoutMs < 1000
  )
    configFail();
  const spec = parseIdHubSettings(settings);
  let session;
  try {
    session = await createSession(timeoutMs);
    const { page } = session;
    let callbackSeen = false,
      otpUsed = false;
    page.on("request", (request) => {
      let target;
      try {
        target =
          typeof request?.url === "function" ? request.url() : request?.url;
      } catch {
        return;
      }
      if (urlMatch(target, spec.callbacks)) callbackSeen = true;
    });
    const deadline = now() + timeoutMs;
    try {
      await page.goto(spec.startUrl, {
        waitUntil: "domcontentloaded",
        timeout: timeoutMs,
      });
    } catch {
      /* Intermediate SSO navigations can abort; the observed URL decides. */
    }
    const login = spec.loginPage;
    const reached = await waitFor(
      page,
      async () =>
        pageMatch(page.url(), login, spec.idHubOrigins) &&
        visible(page, [
          login.account.selector,
          login.password.selector,
          login.submit.selector,
        ]),
      { now, deadline, pollMs }
    );
    if (!reached)
      loginFail("The configured ID Hub login page was not observed");
    // Re-check everything immediately before typing: account and password are
    // never sent to an unverified origin, path or descriptor set.
    if (
      !pageMatch(page.url(), login, spec.idHubOrigins) ||
      !visible(page, [login.account.selector, login.password.selector])
    )
      loginFail();
    await type(page, login.account.selector, account);
    await type(page, login.password.selector, password);
    await press(page, login.submit.selector);
    const landed = await waitFor(
      page,
      async () => {
        if (callbackSeen && urlMatch(page.url(), spec.landingPaths))
          return true;
        if (
          !otpUsed &&
          spec.challengePage &&
          (await challengeReady(page, spec.challengePage, spec.idHubOrigins)())
        ) {
          const code = await requestOtp();
          if (
            typeof code !== "string" ||
            !CODE.test(code) ||
            !pageMatch(page.url(), spec.challengePage, spec.idHubOrigins) ||
            !visible(page, [
              spec.challengePage.code.selector,
              spec.challengePage.submit.selector,
            ])
          ) {
            loginFail("ID Hub one-time code was not provided");
          }
          await type(page, spec.challengePage.code.selector, code);
          await press(page, spec.challengePage.submit.selector);
          otpUsed = true;
        }
        return false;
      },
      { now, deadline, pollMs }
    );
    if (!landed)
      loginFail("The observed Jira callback and landing page did not complete");
    const cookie = cookieHeader(await session.cookies(), spec.cookieNames);
    if (!cookie) loginFail("Required Jira session cookies were not observed");
    return { cookie };
  } catch (error) {
    if (error instanceof IdHubError) throw error;
    loginFail();
  } finally {
    try {
      await session?.close();
    } catch {}
  }
}
export async function login({ account, password, requestOtp, settings } = {}) {
  return runLogin({ account, password, requestOtp, settings });
}
