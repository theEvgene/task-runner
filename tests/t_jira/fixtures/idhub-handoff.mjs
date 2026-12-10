// Offline first-party fixture for the observed direct-HTTP ID Hub cookie
// handoff. It models only the sanitized shapes from the signed Lenovo probes:
// one bridge form, one exact legacy POST, the modern authorize callback, the
// login re-entry with a confirmed Totp state, and the pinned Jira callback.
// No network, browser, files or credentials.
export const IDP = "https://idhub.example.test";
export const JIRA = "https://jira3.tcsbank.ru";
export const START = `${JIRA}/secure/RapidBoard.jspa?rapidView=42`;
export const CALLBACK = `${JIRA}/plugins/servlet/samlsso/oidc`;
export const LANDING = `${JIRA}/secure/Dashboard.jspa`;
export const OIDC = `${IDP}/auth/oidc/authorize?x=fixture`;
export const LOGIN =
  `${IDP}/spa/login?returnUrl=${encodeURIComponent(OIDC)}` +
  `&registration_uri=${encodeURIComponent(`${IDP}/spa/registration`)}` +
  "&acr_values=urn:fixture&max_age=600";
export const HANDOFF_PAGE = `${IDP}/auth/spa/handoff`;
export const LEGACY_SET = "https://twork.tinkoff.ru/auth/cookie/set";
const AUTH_QUERY = (state) =>
  "response_type=code&scope=openid&client_id=jira" +
  `&state=${state}&redirect_uri=${encodeURIComponent(CALLBACK)}` +
  "&response_mode=query&nonce=nonce-1";
export const AUTHORIZE = `${IDP}/auth/connect/authorize/callback?${AUTH_QUERY(
  "state-1"
)}`;
export const AUTHORIZE2 = `${IDP}/auth/connect/authorize/callback?${AUTH_QUERY(
  "state-2"
)}`;
// The live re-entry returned the authorize callback as a root-relative path on
// the same origin with the same state, nonce and pinned redirect_uri, plus
// `acr_values` (the one observed extra key).
export const AUTHORIZE_PATH = `${AUTHORIZE.slice(IDP.length)}&acr_values=urn%3Afixture`;
// The unobserved post-reentry second bridge answer repeats the authorize
// request already validated for the re-entry, in the absolute or the
// root-relative form, with the observed extra `acr_values` key.
export const SECOND_ABSOLUTE = `${IDP}${AUTHORIZE_PATH}`;
export const SECOND_RELATIVE = AUTHORIZE_PATH;
export const REENTRY = `${IDP}/spa/login?returnUrl=${encodeURIComponent(
  AUTHORIZE
)}`;
export const REENTRY_RELATIVE = `${IDP}/spa/login?returnUrl=${encodeURIComponent(
  AUTHORIZE_PATH
)}`;
export const HANDOFF_FORM =
  `<html><body><form method="post" action="${LEGACY_SET}">` +
  '<input type="hidden" name="SetCookieModel" value="synthetic-model"/>' +
  "</form></body></html>";
export const OIDC_FORM =
  `<html><body><form method="post" action="${CALLBACK}">` +
  '<input type="hidden" name="code" value="code-1"/>' +
  '<input type="hidden" name="state" value="state-1"/>' +
  "</form></body></html>";
// Five legacy cookies are what the signed probe observed; only names count.
export const LEGACY_COOKIES = [
  "legacy_session=one; Path=/; Secure; HttpOnly",
  "legacy_device=two; Path=/; Secure",
  "legacy_consent=three; Path=/; Secure",
  "legacy_flow=four; Path=/; Secure",
  "legacy_trace=five; Path=/; Secure",
];
export const SESSION_COOKIES = [
  "JSESSIONID=callback-session; Path=/; Secure; HttpOnly",
  "JiraSDSamlssoLoginV2=synthetic-saml; Path=/",
];
export const settings = (extra = {}) => ({
  schema: "t-jira-idhub/2",
  startUrl: START,
  idHubOrigins: [IDP],
  apiBasePath: "/auth",
  loginPath: "/spa/login",
  callbacks: [CALLBACK],
  landingPaths: [LANDING],
  cookieNames: ["JSESSIONID", "JiraSDSamlssoLoginV2", "atlassian.xsrf.token"],
  ...extra,
});
export const respond = (body, type = "text/html", status = 200, cookies = []) =>
  new Response(body, {
    status,
    headers: [
      ["content-type", type],
      ...cookies.map((cookie) => ["set-cookie", cookie]),
    ],
  });
export const json = (value, cookies = []) =>
  respond(JSON.stringify(value), "application/json", 200, cookies);
export const page = (html, cookies = []) =>
  respond(html, "text/html", 200, cookies);
export const redirect = (location, cookies = []) =>
  new Response(null, {
    status: 302,
    headers: [
      ["location", location],
      ...cookies.map((cookie) => ["set-cookie", cookie]),
    ],
  });
export const PASSWORD_STEP = {
  currentStep: "LoginPassword",
  actions: ["EnterPassword"],
  loginStateId: "state-1",
};
export const REENTRY_STEP = {
  currentStep: "Totp",
  actions: ["EnterTotp", "ChangeToSms"],
  loginStateId: "state-2",
};
// Every override replaces one sanitized server response. Counters expose how
// many times a step was actually reached, so a refusal can prove no replay.
export function fixture(over = {}) {
  const log = [];
  const counts = {
    getState: 0,
    authorize: 0,
    legacy: 0,
    password: 0,
    totp: 0,
    callback: 0,
  };
  let started = false;
  const routes = {
    start: () =>
      redirect(LOGIN, [
        "JSESSIONID=start-session; Path=/; Secure; HttpOnly",
        "atlassian.xsrf.token=pre-xsrf; Path=/",
      ]),
    login: () =>
      page("<html>login</html>", [
        "XSRF-TOKEN=initial%2Bfixture; Path=/auth; Secure",
      ]),
    handoff: () => page(HANDOFF_FORM),
    getState: () =>
      json(PASSWORD_STEP, [
        "idp_session=idp-one; Path=/auth; HttpOnly",
        "XSRF-TOKEN=rotated%2Bfixture; Path=/auth; Secure",
      ]),
    reentryState: () =>
      json(REENTRY_STEP, [
        "idp_session=idp-one; Path=/auth; HttpOnly",
        "XSRF-TOKEN=rotated%2Bfixture; Path=/auth; Secure",
      ]),
    password: () =>
      json({ currentStep: "Complete", redirectUrl: HANDOFF_PAGE }),
    legacy: () => redirect(AUTHORIZE, LEGACY_COOKIES),
    authorize: () =>
      counts.authorize === 1
        ? redirect(REENTRY)
        : redirect(`${CALLBACK}?code=code-1&state=state-2`),
    reentry: () =>
      page("<html>login</html>", [
        "XSRF-TOKEN=reentry%2Bfixture; Path=/auth; Secure",
      ]),
    totp: () =>
      json({ currentStep: "Complete", redirectUrl: AUTHORIZE2 }, [
        "idp_session=idp-two; Path=/auth; HttpOnly",
      ]),
    callback: () => redirect(LANDING, SESSION_COOKIES),
    landing: () =>
      page("<html>board</html>", ["atlassian.xsrf.token=final-xsrf; Path=/"]),
    ...over,
  };
  const route = (method, url, body) => {
    const post = method === "POST";
    if (!post && url.href === START && !started) {
      started = true;
      return "start";
    }
    if (!post && url.href === LOGIN) return "login";
    if (!post && url.pathname === "/spa/login") return "reentry";
    if (post && url.pathname === "/auth/api/login/get-state") {
      counts.getState += 1;
      return counts.getState === 1 ? "getState" : "reentryState";
    }
    if (post && url.pathname === "/auth/api/login/request") {
      const action = JSON.parse(body).action;
      if (action === "EnterTotp") {
        counts.totp += 1;
        return "totp";
      }
      counts.password += 1;
      return "password";
    }
    if (!post && url.href === HANDOFF_PAGE) return "handoff";
    if (post && url.href === LEGACY_SET) {
      counts.legacy += 1;
      return "legacy";
    }
    if (!post && url.pathname === "/auth/connect/authorize/callback") {
      counts.authorize += 1;
      return "authorize";
    }
    if (!post && url.href === REENTRY) return "reentry";
    if (
      !post &&
      url.origin === JIRA &&
      url.pathname === "/plugins/servlet/samlsso/oidc"
    ) {
      counts.callback += 1;
      return "callback";
    }
    if (!post && url.href === LANDING) return "landing";
    return null;
  };
  const fetchImpl = async (input, init = {}) => {
    const url = new URL(String(input));
    const method = init.method ?? "GET";
    log.push({
      url: url.href,
      origin: url.origin,
      method,
      headers: { ...init.headers },
      body: init.body === undefined ? undefined : String(init.body),
    });
    const key = route(
      method,
      url,
      init.body === undefined ? undefined : String(init.body)
    );
    if (!key || !(key in routes))
      return respond("not found", "text/plain", 404);
    return typeof routes[key] === "function"
      ? routes[key](url, init)
      : routes[key];
  };
  return { log, counts, fetchImpl };
}
// The full two-handoff flow: the first bridge answer is the observed 7-key
// absolute authorize URL; after the re-entry TOTP the server serves the handoff
// form once more and answers with `second`, the unobserved post-reentry bridge
// Location. Identity values stay those of the first handoff, so a conforming
// second answer repeats the same state, nonce, client_id and redirect_uri.
export function twoHandoff(second, { reentry = REENTRY, ...over } = {}) {
  let authorize = 0;
  let legacy = 0;
  return fixture({
    totp: () => json({ currentStep: "Complete", redirectUrl: AUTHORIZE }),
    legacy: () => {
      legacy += 1;
      if (legacy === 1) return redirect(AUTHORIZE, LEGACY_COOKIES);
      return typeof second === "function" ? second() : second;
    },
    authorize: () => {
      authorize += 1;
      if (authorize === 1) return redirect(reentry);
      if (authorize === 2) return page(HANDOFF_FORM);
      return redirect(`${CALLBACK}?code=code-1&state=state-1`);
    },
    ...over,
  });
}
export const idpPost = (fx) =>
  fx.log.filter((entry) => entry.origin === IDP && entry.method === "POST");
export const bodies = (fx) =>
  idpPost(fx).map((entry) => JSON.parse(entry.body));
export const legacyPost = (fx) =>
  fx.log.filter((entry) => entry.method === "POST" && entry.url === LEGACY_SET);
export const jiraRequests = (fx) =>
  fx.log.filter((entry) => entry.origin === JIRA);
