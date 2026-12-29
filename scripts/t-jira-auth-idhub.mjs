// Direct HTTP provider entry for the opt-in managed Jira login; the flow and
// refusal boundaries are in docs/t-jira-auth.md. No browser, profile or
// fingerprint field. Jira, ID Hub and legacy-SSO cookies live in separate
// in-memory jars, and only the configured Jira cookie header leaves this
// module. The HTML form parser and the cookie jar are reviewed sibling modules.
import {
  cookieHeader,
  liveCookies,
  sortedHeader,
  storeCookies,
} from "./t-jira-auth-cookies.mjs";
import {
  AUTHORIZE_CALLBACK,
  COOKIE_SET_URL,
  LEGACY_ORIGIN,
  FormError,
  authorizeReturn,
  handoffTarget,
  isTimeoutError,
  parsePageForm,
  secondHandoffTarget,
} from "./t-jira-auth-forms.mjs";
// Kept exported for the reviewed cookie-header contract test.
export { cookieHeader };
import {
  IdHubError,
  parseIdHubSettings,
  JIRA_ORIGIN,
  WIKI,
  fail,
  configFail,
  isRecord,
  parseSettings,
} from "./t-jira-auth-settings.mjs";
export { IdHubError, parseIdHubSettings };
import { parseWikiHtml } from "./t-jira-auth-html.mjs";
const ACCOUNT = /^[a-z0-9._@-]{1,200}$/i;
// The observed TOTP control auto-submits exactly six digits.
const CODE = /^\d{6}$/;
const REDIRECTS = [301, 302, 303, 307, 308];
const JSON_LIMIT = 64 * 1024;
const HTML_LIMIT = 1024 * 1024;
const MAX_HOPS = 8;
// One login may reach the bridge, the observed login re-entry, then the bridge
// once more. Anything beyond these bounds refuses instead of looping.
const MAX_TAIL = 6;
const MAX_HANDOFFS = 2;

// Every login failure names the approved stage it stopped at, plus an
// allowlisted reason and observed status. No server text, URL, query, body,
// credential or cookie value is ever placed here.
let stage = "provider-startup";
const loginFail = (
  message = "Local ID Hub login did not complete",
  why = "response",
  status
) => fail("JIRA_AUTH_LOGIN_FAILED", message, { stage, reason: why, status });
const formError = (error) => {
  if (!(error instanceof FormError)) throw error;
  loginFail(undefined, error.reason, error.status);
};
const timeoutError = isTimeoutError;
let stageReporter;
const phase = (name) => {
  stage = name;
  try {
    stageReporter?.(name);
  } catch {}
};
const must200 = (r) => {
  if (r.status !== 200) loginFail(undefined, "http-status", r.status);
};
async function readText(response, limit) {
  if (!response.body) return "";
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    let chunk;
    try {
      chunk = await reader.read();
    } catch (error) {
      loginFail(undefined, timeoutError(error) ? "timeout" : "request");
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
function scopeOf(url, spec) {
  if (url.origin === new URL(spec.startUrl).origin) return "jira";
  if (url.origin === LEGACY_ORIGIN) return "legacy";
  return spec.idHubOrigins.includes(url.origin) ? "idhub" : null;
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
  } catch (error) {
    loginFail(
      "The local ID Hub login request failed",
      timeoutError(error) ? "timeout" : "request"
    );
  }
  if (!response || typeof response.status !== "number" || !response.headers)
    loginFail();
  const set =
    typeof response.headers.getSetCookie === "function"
      ? response.headers.getSetCookie()
      : [];
  storeCookies(ctx.jar[scope], target, set);
  return { response, url: target, set };
}
async function follow(ctx, started, allowed) {
  let current = started;
  for (let hops = 0; ; hops += 1) {
    if (!REDIRECTS.includes(current.response.status)) return current;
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
  const headers = {
    "content-type": "application/json",
    accept: "application/json",
  };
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
    loginFail(
      "ID Hub rejected the login request",
      "http-status",
      response.status
    );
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
    loginFail(
      "ID Hub requested an unproven TOTP enrollment step",
      "enrollment"
    );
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
function redirectTo(response, base) {
  const value = response.headers.get("location");
  if (!value) loginFail(undefined, "redirect");
  let next;
  try {
    next = new URL(value, base);
  } catch {
    loginFail(undefined, "redirect");
  }
  if (next.protocol !== "https:" || next.username || next.password || next.hash)
    loginFail(undefined, "redirect");
  return next;
}
// One operator prompt per challenge, at most two per login; never automatic.
async function askOtp(ctx) {
  if (ctx.prompts >= 2) loginFail(undefined, "otp");
  ctx.prompts += 1;
  phase("otp-request");
  let code;
  try {
    code = await ctx.requestOtp();
  } catch {
    loginFail("ID Hub one-time code was not provided", "otp");
  }
  if (typeof code !== "string" || !CODE.test(code))
    loginFail("ID Hub one-time code was not provided", "otp");
  return code;
}
// Follows only first-party modern HTTPS redirects after completion. The single
// observed login re-entry is allowed once and only after the cookie handoff.
async function advance(ctx, link) {
  if (++ctx.tail > MAX_TAIL) loginFail(undefined, "redirect");
  for (let hops = 0; ; hops += 1) {
    const current = await request(ctx, link, { scope: "idhub" });
    if (!REDIRECTS.includes(current.response.status)) {
      must200(current.response);
      if (
        !/^text\/html\b/i.test(
          current.response.headers.get("content-type") ?? ""
        )
      )
        loginFail(undefined, "page");
      return { page: current.response };
    }
    if (hops >= MAX_HOPS) loginFail(undefined, "redirect");
    const next = redirectTo(current.response, current.url);
    const scope = scopeOf(next, ctx.spec);
    if (scope === "jira") return { callback: next };
    if (scope !== "idhub" || next.origin !== ctx.origin)
      loginFail(undefined, "redirect");
    if (next.pathname === ctx.spec.loginPath)
      return { link: await reenter(ctx, next, current.url) };
    link = next.href;
  }
}
// The observed re-entry: exact login path with only returnUrl, modern cookies
// and XSRF, a confirmed Totp challenge, operator OTP only, never the password.
// The server returns that returnUrl as a same-origin root-relative authorize
// path; the raw string is forwarded, resolved only for the boundary check.
async function reenter(ctx, next, prior) {
  phase("reentry");
  if (ctx.handoffs === 0 || ctx.reentered) loginFail(undefined, "step");
  ctx.reentered = true;
  const keys = [...next.searchParams.keys()];
  const returnUrl = next.searchParams.get("returnUrl");
  if (keys.length !== 1 || keys[0] !== "returnUrl")
    loginFail(undefined, "page");
  if (
    !prior ||
    prior.origin !== ctx.origin ||
    prior.pathname !== AUTHORIZE_CALLBACK
  )
    loginFail(undefined, "step");
  let returned;
  try {
    returned = authorizeReturn(returnUrl, next, ctx.origin, prior);
  } catch (error) {
    formError(error);
  }
  // The latest authorize context the server returned binds the second handoff.
  ctx.authorize = returned;
  const page = await request(ctx, next, { scope: "idhub" });
  must200(page.response);
  if (
    page.url.pathname !== ctx.spec.loginPath ||
    !/^text\/html\b/i.test(page.response.headers.get("content-type") ?? "")
  )
    loginFail(undefined, "page");
  let value = await api(ctx, "get-state", { returnUrl });
  if (
    stateStep(value) !== "Totp" ||
    !Array.isArray(value.actions) ||
    !value.actions.includes("EnterTotp")
  )
    loginFail("ID Hub did not present the expected re-entry challenge", "step");
  const code = await askOtp(ctx);
  phase("otp-action");
  value = await api(
    ctx,
    "request",
    requestBody({ returnUrl }, value, { totpCode: code, action: "EnterTotp" })
  );
  if (stateStep(value) !== "Complete")
    loginFail("ID Hub did not complete the re-entry login", "step");
  const redirect = value.redirectUrl;
  if (typeof redirect !== "string" || redirect.length > 2048) loginFail();
  let link;
  try {
    link = new URL(redirect, page.url);
  } catch {
    loginFail();
  }
  if (
    link.protocol !== "https:" ||
    link.origin !== ctx.origin ||
    link.username ||
    link.password ||
    link.hash
  )
    loginFail(undefined, "redirect");
  return link;
}
// Each tail page is either the pinned Jira OIDC form_post or the observed
// handoff form; the latter is posted once, with its single field only.
async function tail(ctx, link) {
  const step = await advance(ctx, link);
  if (step.callback) return finishJira(ctx, step.callback);
  if (step.link) return tail(ctx, step.link.href);
  phase("form-post");
  let form;
  try {
    form = parsePageForm(
      await readText(step.page, HTML_LIMIT),
      ctx.spec.callbacks
    );
  } catch (error) {
    formError(error);
  }
  if (form.kind === "oidc") return finishJira(ctx, form);
  phase("handoff");
  if (ctx.handoffs >= MAX_HANDOFFS) loginFail(undefined, "form-count");
  ctx.handoffs += 1;
  // The observed flow may serve the bridge once more after the re-entry TOTP.
  // Its answer is a separate boundary with its own stage so a receipt names it.
  const second = ctx.handoffs === MAX_HANDOFFS;
  if (second) phase("handoff-reentry");
  const sent = await request(ctx, COOKIE_SET_URL, {
    scope: "legacy",
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: form.body,
  });
  if (!sent.set.length || sent.set.length > 32)
    loginFail("The legacy cookie bridge did not set a session", "cookies");
  if (!liveCookies(ctx.jar.legacy, sent.url).length)
    loginFail("The legacy cookie bridge did not set a session", "cookies");
  let next;
  try {
    next = second
      ? secondHandoffTarget(
          sent.response,
          ctx.origin,
          ctx.authorize,
          ctx.spec.callbacks
        )
      : handoffTarget(sent.response, sent.url, ctx.origin, ctx.spec.callbacks);
  } catch (error) {
    formError(error);
  }
  if (second) phase("handoff-follow");
  else ctx.authorize = next;
  return tail(ctx, next.href);
}
async function finishJira(ctx, callback) {
  phase("jira-callback");
  let sent;
  if (callback instanceof URL) {
    if (!ctx.spec.callbacks.includes(callback.origin + callback.pathname))
      loginFail(undefined, "form-action");
    sent = await request(ctx, callback, { scope: "jira" });
  } else {
    sent = await request(ctx, callback.action, {
      scope: "jira",
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: callback.body,
    });
  }
  phase("jira-landing");
  const landing = await follow(ctx, sent, ["jira"]);
  must200(landing.response);
  if (
    !ctx.spec.landingPaths.includes(landing.url.origin + landing.url.pathname)
  )
    loginFail("The Jira landing page did not complete", "landing");
  phase("cookies");
  if (!ctx.targets) return { cookie: sessionCookie(ctx, landing.url) };

  phase("wiki-read");
  const pages = [];
  for (const target of ctx.targets) {
    const id = target.pathname.split("/").pop();
    phase(`wiki-rest-${pages.length + 1}`);
    const get = async (url, accept) => {
      const cookie = sessionCookie(ctx, url);
      if (ctx.now() >= ctx.deadline) loginFail();
      const response = await ctx.fetchImpl(url.href, {
        method: "GET",
        redirect: "error",
        signal: AbortSignal.timeout(ctx.deadline - ctx.now() || 1),
        headers: { cookie, accept },
      });
      if (response.redirected || (response.url && response.url !== url.href))
        loginFail(undefined, "redirect");
      return response;
    };
    const response = await get(target, "application/json");
    if (ctx.htmlFallback && response.status === 404) {
      await response.body?.cancel();
      phase(`wiki-html-${pages.length + 1}`);
      const view = new URL("/pages/viewpage.action?pageId=" + id, WIKI);
      const r =
        landing.url.href === view.href
          ? landing.response
          : await get(view, "text/html");
      if (r.redirected || (r.url && r.url !== view.href))
        loginFail(undefined, "redirect");
      must200(r);
      if (
        r.headers.get("content-type")?.split(";")[0].trim().toLowerCase() !==
        "text/html"
      )
        loginFail();
      const input = await readText(r, 8 * 1024 * 1024);
      const { title, html } = parseWikiHtml(
        id,
        input,
        ctx.deadline - ctx.now()
      );
      pages.push({ id, title, html });
      continue;
    }
    must200(response);
    const data = JSON.parse(await readText(response, 8 * 1024 * 1024));
    const storage = data?.body?.storage?.value;
    if (
      data?.id !== id ||
      typeof data.title !== "string" ||
      typeof storage !== "string"
    )
      loginFail();
    pages.push({ id: data.id, title: data.title, storage });
  }
  return pages;
}
function sessionCookie(ctx, url) {
  const cookie = cookieHeader(
    liveCookies(ctx.jar.jira, url).map((item) => ({
      name: item.name,
      value: item.value,
      domain: item.hostOnly ? item.domain : `.${item.domain}`,
    })),
    ctx.spec.cookieNames,
    url.origin
  );
  if (!cookie)
    loginFail("Required Jira session cookies were not observed", "cookies");
  return cookie;
}
export async function runLogin(options) {
  return runService(options, JIRA_ORIGIN);
}

// Accept only the managed provider inputs. Never accept a cached session.
export function validateWikiIds(ids) {
  if (
    !Array.isArray(ids) ||
    !ids.length ||
    ids.length > 3 ||
    new Set(ids).size !== ids.length ||
    !Array.from(ids).every(
      (id) => typeof id === "string" && /^[1-9][0-9]{0,18}$/.test(id)
    )
  )
    configFail();
}
export function parseWikiSettings(settings) {
  return parseSettings(settings, WIKI);
}
export async function readWikiPages(ids, options) {
  validateWikiIds(ids);
  const targets = ids.map(
    (id) => new URL("/rest/api/content/" + id + "?expand=body.storage", WIKI)
  );
  return runService(options, WIKI, targets);
}
async function runService(
  {
    account,
    password,
    requestOtp,
    settings,
    reportStage,
    fetchImpl = globalThis.fetch,
    htmlFallback,
    timeoutMs = 180000,
    now = Date.now,
  } = {},
  origin,
  targets
) {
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
  const spec = parseSettings(settings, origin);
  stageReporter = typeof reportStage === "function" ? reportStage : undefined;
  const ctx = {
    spec,
    htmlFallback: htmlFallback === true,
    targets,
    fetchImpl,
    now,
    deadline: now() + timeoutMs,
    origin: undefined,
    requestOtp,
    jar: { jira: new Map(), idhub: new Map(), legacy: new Map() },
    tail: 0,
    handoffs: 0,
    authorize: undefined,
    reentered: false,
    prompts: 0,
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
      const code = await askOtp(ctx);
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
    if (
      next.protocol !== "https:" ||
      next.origin !== ctx.origin ||
      next.username ||
      next.password ||
      next.hash
    )
      loginFail(undefined, "redirect");
    return await tail(ctx, next.href);
  } catch (error) {
    if (error instanceof IdHubError) throw error;
    loginFail();
  } finally {
    stageReporter = undefined;
  }
}
export async function login({
  account,
  password,
  requestOtp,
  settings,
  reportStage,
} = {}) {
  return runLogin({ account, password, requestOtp, settings, reportStage });
}
