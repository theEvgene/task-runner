// Direct HTTP provider for the opt-in managed Jira login; the flow and refusal
// boundaries are in docs/t-jira-auth.md. No browser, profile or fingerprint
// field; Jira and ID Hub cookies stay in separate in-memory scopes, and only
// the configured Jira cookie header leaves this module (one login per process).
const SCHEMA = "t-jira-idhub/2";
const JIRA_ORIGIN = "https://jira3.tcsbank.ru";
// Only observed Jira-context names may cross the provider boundary.
const COOKIE_NAMES = new Set([
  "JSESSIONID",
  "JiraSDSamlssoLoginV2",
  "atlassian.xsrf.token",
]);
const ACCOUNT = /^[a-z0-9._@-]{1,200}$/i;
// The observed TOTP control auto-submits exactly six digits.
const CODE = /^\d{6}$/;
const BASE_PATH = /^\/[A-Za-z0-9._~-]+(?:\/[A-Za-z0-9._~-]+)*$/;
const JSON_LIMIT = 64 * 1024;
const HTML_LIMIT = 1024 * 1024;
const MAX_HOPS = 8;

export class IdHubError extends Error {
  constructor(code, message, detail) {
    super(message);
    this.name = "IdHubError";
    this.code = code;
    this.detail = detail;
  }
}
const fail = (code, message, detail) => {
  throw new IdHubError(code, message, detail);
};
const configFail = () =>
  fail("JIRA_AUTH_CONFIG", "Configure explicit ID Hub login descriptors");
// Every login failure names the approved stage it stopped at, plus an
// allowlisted reason and observed status. No server text, URL, query, body,
// credential or cookie value is ever placed here.
let stage = "provider-startup";
const loginFail = (
  message = "Local ID Hub login did not complete",
  why = "response",
  status
) => fail("JIRA_AUTH_LOGIN_FAILED", message, { stage, reason: why, status });
const formFail = (reason = "form") => loginFail(undefined, reason);
const phase = (name) => (stage = name);
const must200 = (r) => {
  if (r.status !== 200) loginFail(undefined, "http-status", r.status);
};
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
function exactJiraUrl(value) {
  const url = absoluteUrl(value);
  if (url.origin !== JIRA_ORIGIN || url.search || url.hash) configFail();
  return url.origin + url.pathname;
}
// The profile is an explicit per-install contract. Unknown keys, foreign
// origins and loose values refuse; no wire field is defaulted or guessed.
export function parseIdHubSettings(value) {
  if (
    !exactKeys(value, [
      "schema",
      "startUrl",
      "idHubOrigins",
      "apiBasePath",
      "loginPath",
      "callbacks",
      "landingPaths",
      "cookieNames",
    ]) ||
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
  if (
    typeof value.apiBasePath !== "string" ||
    value.apiBasePath.length > 200 ||
    !BASE_PATH.test(value.apiBasePath)
  )
    configFail();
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
    apiBasePath: value.apiBasePath,
    loginPath: pathname(value.loginPath),
    callbacks: Object.freeze(callbacks),
    landingPaths: Object.freeze(landingPaths),
    cookieNames: Object.freeze([...names]),
  });
}
function cookieApplies(domain, host) {
  if (typeof domain !== "string") return false;
  const lower = domain.toLowerCase();
  return lower === host || (lower.startsWith(".") && host.endsWith(lower));
}
// Only the canonical Jira host context, only the configured observed names,
// all required. XSRF token/header mapping is not guessed: the caller receives
// the cookie header and nothing else.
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
function scopeOf(url, spec) {
  if (url.origin === JIRA_ORIGIN) return "jira";
  return spec.idHubOrigins.includes(url.origin) ? "idhub" : null;
}
function defaultPath(pathname) {
  const index = pathname.lastIndexOf("/");
  return index <= 0 ? "/" : pathname.slice(0, index);
}
function storeCookies(jar, url, list) {
  const host = url.hostname.toLowerCase();
  for (const text of list) {
    const pieces = String(text).split(";");
    const pair = pieces.shift();
    const equals = pair.indexOf("=");
    if (equals <= 0) continue;
    const name = pair.slice(0, equals).trim();
    const value = pair.slice(equals + 1).trim();
    if (
      !/^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,256}$/.test(name) ||
      !/^[\x21-\x7e]{0,4096}$/.test(value)
    )
      continue;
    let domain = host,
      domainSet = false,
      path = defaultPath(url.pathname),
      expires = Infinity;
    for (const attribute of pieces) {
      const at = attribute.indexOf("=");
      const key = (at < 0 ? attribute : attribute.slice(0, at))
        .trim()
        .toLowerCase();
      const val = at < 0 ? "" : attribute.slice(at + 1).trim();
      if (key === "domain") {
        domainSet = true;
        domain = val.toLowerCase().replace(/^\./, "");
      } else if (key === "path") {
        if (val.startsWith("/")) path = val;
      } else if (key === "max-age") {
        const seconds = Number(val);
        if (Number.isFinite(seconds))
          expires = seconds <= 0 ? 0 : Date.now() + seconds * 1000;
      } else if (key === "expires") {
        const at2 = Date.parse(val);
        if (!Number.isNaN(at2)) expires = at2;
      }
    }
    if (domainSet && domain !== host && !host.endsWith(`.${domain}`)) continue;
    const key = `${name}|${domain}|${path}`;
    if (expires !== Infinity && expires <= Date.now()) jar.delete(key);
    else
      jar.set(key, {
        name,
        value,
        domain,
        hostOnly: !domainSet,
        path,
        expires,
      });
  }
}
function pathMatches(requestPath, cookiePath) {
  if (requestPath === cookiePath) return true;
  if (!requestPath.startsWith(cookiePath)) return false;
  return cookiePath.endsWith("/") || requestPath[cookiePath.length] === "/";
}
function liveCookies(jar, url) {
  const host = url.hostname.toLowerCase();
  const path = url.pathname || "/";
  const list = [];
  for (const cookie of jar.values()) {
    if (cookie.expires !== Infinity && cookie.expires <= Date.now()) continue;
    if (
      cookie.hostOnly
        ? host !== cookie.domain
        : !(host === cookie.domain || host.endsWith(`.${cookie.domain}`))
    )
      continue;
    if (!pathMatches(path, cookie.path)) continue;
    const shadow = list.findIndex((item) => item.name === cookie.name);
    if (shadow >= 0) {
      if (list[shadow].path.length >= cookie.path.length) continue;
      list.splice(shadow, 1);
    }
    list.push(cookie);
  }
  return list;
}
function sortedHeader(cookies) {
  return cookies
    .sort(
      (a, b) =>
        b.path.length - a.path.length ||
        (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
    )
    .map((cookie) => `${cookie.name}=${cookie.value}`)
    .join("; ");
}
async function readText(response, limit) {
  if (!response.body) return "";
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    let chunk;
    try {
      chunk = await reader.read();
    } catch {
      loginFail(undefined, "request");
    }
    if (chunk.done) break;
    size += chunk.value.byteLength;
    if (size > limit) {
      try {
        await reader.cancel();
      } catch {}
      loginFail("The local ID Hub login response was too large");
    }
    chunks.push(Buffer.from(chunk.value));
  }
  return Buffer.concat(chunks).toString("utf8");
}
async function request(
  ctx,
  url,
  { scope, method = "GET", headers = {}, body } = {}
) {
  const target = new URL(url);
  if (
    target.protocol !== "https:" ||
    target.username ||
    target.password ||
    scopeOf(target, ctx.spec) !== scope
  )
    loginFail(undefined, "redirect");
  const cookies = liveCookies(ctx.jar[scope], target);
  let response;
  try {
    response = await ctx.fetchImpl(target.href, {
      method,
      redirect: "manual",
      signal: AbortSignal.timeout(Math.max(1, ctx.deadline - ctx.now())),
      headers: {
        ...headers,
        ...(cookies.length ? { cookie: sortedHeader(cookies) } : {}),
      },
      ...(body === undefined ? {} : { body }),
    });
  } catch {
    loginFail("The local ID Hub login request failed", "request");
  }
  if (!response || typeof response.status !== "number" || !response.headers)
    loginFail();
  const set =
    typeof response.headers.getSetCookie === "function"
      ? response.headers.getSetCookie()
      : [];
  storeCookies(ctx.jar[scope], target, set);
  return { response, url: target };
}
async function follow(ctx, started, allowed) {
  let current = started;
  for (let hops = 0; ; hops += 1) {
    if (![301, 302, 303, 307, 308].includes(current.response.status))
      return current;
    if (hops >= MAX_HOPS) loginFail(undefined, "redirect");
    const location = current.response.headers.get("location");
    if (!location) loginFail(undefined, "redirect");
    const next = new URL(location, current.url);
    const scope = scopeOf(next, ctx.spec);
    if (!scope || !allowed.includes(scope)) loginFail(undefined, "redirect");
    current = await request(ctx, next, { scope });
  }
}
async function api(ctx, action, payload) {
  const target = `${ctx.origin}${ctx.spec.apiBasePath}/api/login/${action}`;
  const xsrf = liveCookies(ctx.jar.idhub, new URL(target)).find(
    (cookie) => cookie.name === "XSRF-TOKEN"
  );
  const headers = { "content-type": "application/json", accept: "application/json" };
  if (xsrf) {
    const value = decodeURIComponent(xsrf.value);
    if (!/^[\x21-\x7e]+$/.test(value)) loginFail();
    headers["x-xsrf-token"] = value;
  }
  const { response } = await request(ctx, target, {
    scope: "idhub",
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  });
  if (response.status !== 200)
    loginFail("ID Hub rejected the login request", "http-status", response.status);
  const bodyText = await readText(response, JSON_LIMIT);
  let value;
  try {
    value = JSON.parse(bodyText);
  } catch {
    loginFail("ID Hub returned an unexpected response");
  }
  if (!isRecord(value)) loginFail("ID Hub returned an unexpected response");
  return value;
}
// Every step must be one the approved flow proves; unknown steps, error codes,
// cooldowns, device proofs and enrollment stop before any secret use.
function stateStep(value) {
  if (value.errorCode !== undefined && value.errorCode !== null)
    loginFail("ID Hub refused the login step", "step");
  if (value.hasValidationFailed === true)
    loginFail("ID Hub refused the login step", "step");
  if (
    value.createTotpAfterLogin === true ||
    value.updateTotpAfterLogin === true
  )
    loginFail("ID Hub requested an unproven TOTP enrollment step", "enrollment");
  const cooldown = value.loginStepCooldown;
  if (cooldown !== undefined && cooldown !== null) {
    if (
      !isRecord(cooldown) ||
      (cooldown.state !== undefined && typeof cooldown.state !== "string")
    )
      loginFail();
    if (cooldown.state === "Cooldown")
      loginFail("ID Hub login is temporarily blocked", "cooldown");
  }
  if (typeof value.currentStep !== "string" || value.currentStep.length > 32)
    loginFail("ID Hub returned an unexpected response", "step");
  return value.currentStep;
}
function stateId(value) {
  const id = value.loginStateId;
  if (id === undefined || id === null) return undefined;
  if (typeof id !== "string" || !id || id.length > 512) loginFail();
  return id;
}
// Server returnUrl/session state is forwarded verbatim; nothing is rebuilt.
function requestBody(base, value, extra) {
  return {
    ...extra,
    currentStep: value.currentStep,
    loginStateId: stateId(value),
    returnUrl: base.returnUrl,
    registrationUrl: base.registrationUrl,
    acrValues: base.acrValues,
    maxAge: base.maxAge,
  };
}
function decode(text) {
  return text.replace(
    /&(#x?[0-9a-f]+|amp|lt|gt|quot|apos);/gi,
    (all, entity) => {
      const lower = entity.toLowerCase();
      if (lower === "amp") return "&";
      if (lower === "lt") return "<";
      if (lower === "gt") return ">";
      if (lower === "quot") return '"';
      if (lower === "apos") return "'";
      const code = lower.startsWith("#x")
        ? parseInt(lower.slice(2), 16)
        : parseInt(lower.slice(1), 10);
      if (!Number.isSafeInteger(code) || code < 1 || code > 0x10ffff)
        return all;
      return String.fromCodePoint(code);
    }
  );
}
function attributes(source) {
  const found = new Map();
  const pattern =
    /([A-Za-z_:][-A-Za-z0-9_:.]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let match;
  while ((match = pattern.exec(source))) {
    const name = match[1].toLowerCase();
    if (found.has(name)) formFail();
    found.set(name, decode(match[2] ?? match[3] ?? match[4] ?? ""));
  }
  return found;
}
// Accepts only the expected OIDC form_post: one form, POST, pinned Jira
// callback action and hidden fields. Values are forwarded, never interpreted.
function formPost(html, callbacks) {
  // The HTTP client never executes the auto-submit script or fallback controls.
  html = html.replace(/<(script|noscript)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "");
  if (/<(script|noscript|iframe|object|embed)\b/i.test(html)) formFail();
  const forms = html.match(/<form\b[\s\S]*?<\/form\s*>/gi) ?? [];
  if (forms.length !== 1) formFail("form-count");
  const raw = forms[0];
  const open = /^<form\b([^>]*)>/i.exec(raw);
  if (!open) formFail();
  const form = attributes(open[1]);
  if ((form.get("method") ?? "").toLowerCase() !== "post") formFail();
  const action = form.get("action");
  if (!action || action.length > 2048 || !/^https:\/\//i.test(action))
    formFail();
  let target;
  try {
    target = new URL(action);
  } catch {
    formFail();
  }
  if (
    target.protocol !== "https:" ||
    target.username ||
    target.password ||
    target.search ||
    target.hash ||
    !callbacks.includes(target.href)
  )
    formFail("form-action");
  const inputs = raw.match(/<input\b[^>]*>/gi) ?? [];
  if (!inputs.length || inputs.length > 32) formFail();
  const fields = [];
  const names = new Set();
  let total = 0;
  for (const tag of inputs) {
    const item = attributes(tag.replace(/^<input\b/i, "").replace(/>$/, ""));
    if ((item.get("type") ?? "").toLowerCase() !== "hidden") formFail();
    const name = item.get("name");
    const value = item.get("value");
    if (
      !name ||
      value === undefined ||
      !/^[A-Za-z0-9._~-]{1,200}$/.test(name) ||
      names.has(name) ||
      value.length > 16384
    )
      formFail();
    names.add(name);
    fields.push([name, value]);
    total += name.length + value.length;
  }
  if (total > 64 * 1024 || !names.has("code") || !names.has("state"))
    formFail("form-fields");
  return { action: target.href, body: new URLSearchParams(fields).toString() };
}
export async function runLogin({
  account,
  password,
  requestOtp,
  settings,
  fetchImpl = globalThis.fetch,
  timeoutMs = 180000,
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
    typeof fetchImpl !== "function" ||
    !Number.isSafeInteger(timeoutMs) ||
    timeoutMs < 1000
  )
    configFail();
  const spec = parseIdHubSettings(settings);
  const ctx = {
    spec,
    fetchImpl,
    now,
    deadline: now() + timeoutMs,
    origin: undefined,
    jar: { jira: new Map(), idhub: new Map() },
  };
  try {
    phase("jira-redirect");
    const page = await follow(
      ctx,
      await request(ctx, spec.startUrl, { scope: "jira" }),
      ["jira", "idhub"]
    );
    must200(page.response);
    if (
      !spec.idHubOrigins.includes(page.url.origin) ||
      page.url.pathname !== spec.loginPath ||
      !/^text\/html\b/i.test(page.response.headers.get("content-type") ?? "")
    )
      loginFail("The configured ID Hub login page was not observed", "page");
    ctx.origin = page.url.origin;
    const base = {
      returnUrl: page.url.searchParams.get("returnUrl") ?? undefined,
      registrationUrl:
        page.url.searchParams.get("registration_uri") ?? undefined,
      acrValues: page.url.searchParams.get("acr_values") ?? undefined,
      maxAge: page.url.searchParams.get("max_age") ?? undefined,
    };
    // get-state carries no fingerprint: that identifier is browser-produced.
    phase("idhub-state");
    let value = await api(ctx, "get-state", { ...base });
    if (stateStep(value) !== "LoginPassword")
      loginFail("ID Hub did not present the password step", "step");
    phase("idhub-password");
    value = await api(
      ctx,
      "request",
      requestBody(base, value, {
        login: account,
        password,
        action: "EnterPassword",
      })
    );
    let step = stateStep(value);
    if (step === "Totp") {
      if (!Array.isArray(value.actions) || !value.actions.includes("EnterTotp"))
        loginFail("ID Hub presented an unknown challenge", "step");
      let code;
      phase("otp-request");
      try {
        code = await requestOtp();
      } catch {
        loginFail("ID Hub one-time code was not provided", "otp");
      }
      if (typeof code !== "string" || !CODE.test(code))
        loginFail("ID Hub one-time code was not provided", "otp");
      phase("otp-action");
      value = await api(
        ctx,
        "request",
        requestBody(base, value, { totpCode: code, action: "EnterTotp" })
      );
      step = stateStep(value);
    }
    if (step !== "Complete")
      loginFail("ID Hub did not complete the login", "step");
    const redirect = value.redirectUrl;
    if (typeof redirect !== "string" || redirect.length > 2048) loginFail();
    let next;
    try {
      next = new URL(redirect, page.url);
    } catch {
      loginFail();
    }
    phase("form-post");
    const oidc = await follow(
      ctx,
      await request(ctx, next, { scope: "idhub" }),
      ["idhub"]
    );
    must200(oidc.response);
    if (!/^text\/html\b/i.test(oidc.response.headers.get("content-type") ?? ""))
      formFail("form-content");
    const form = formPost(
      await readText(oidc.response, HTML_LIMIT),
      spec.callbacks
    );
    phase("jira-callback");
    const sent = await request(ctx, form.action, {
      scope: "jira",
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: form.body,
    });
    phase("jira-landing");
    const landing = await follow(ctx, sent, ["jira"]);
    must200(landing.response);
    if (!spec.landingPaths.includes(landing.url.origin + landing.url.pathname))
      loginFail("The Jira landing page did not complete", "landing");
    phase("cookies");
    const cookie = cookieHeader(
      liveCookies(ctx.jar.jira, landing.url).map((item) => ({
        name: item.name,
        value: item.value,
        domain: item.hostOnly ? item.domain : `.${item.domain}`,
      })),
      spec.cookieNames
    );
    if (!cookie)
      loginFail("Required Jira session cookies were not observed", "cookies");
    return { cookie };
  } catch (error) {
    if (error instanceof IdHubError) throw error;
    loginFail();
  }
}
export async function login({ account, password, requestOtp, settings } = {}) {
  return runLogin({ account, password, requestOtp, settings });
}
