// Bounded HTML form and legacy-bridge validation for the shipped ID Hub
// provider. Pure functions over an already fetched response: no network, no
// cookie access, no server text in errors. Reason codes are the provider's
// fixed diagnostic vocabulary.
export const LEGACY_ORIGIN = "https://twork.tinkoff.ru";
// The approved legacy cookie bridge: one exact HTTPS URL, one form field.
export const COOKIE_SET_URL = `${LEGACY_ORIGIN}/auth/cookie/set`;
export const AUTHORIZE_CALLBACK = "/auth/connect/authorize/callback";
const TIMEOUT_CODES = new Set([
  "ABORT_ERR",
  "ETIMEDOUT",
  "UND_ERR_CONNECT_TIMEOUT",
  "UND_ERR_HEADERS_TIMEOUT",
  "UND_ERR_BODY_TIMEOUT",
]);
export const isTimeoutError = (error) => {
  const seen = new Set();
  for (
    let current = error, depth = 0;
    current != null && depth < 8;
    depth += 1
  ) {
    if (typeof current !== "object" && typeof current !== "function") break;
    if (seen.has(current)) break;
    seen.add(current);
    if (
      current.name === "TimeoutError" ||
      current.name === "AbortError" ||
      TIMEOUT_CODES.has(current.code)
    )
      return true;
    current = current.cause;
  }
  return false;
};
// Server-supplied authorize query keys; the value is forwarded, never rebuilt.
const CALLBACK_PARAMS = new Set([
  "response_type",
  "scope",
  "client_id",
  "state",
  "redirect_uri",
  "response_mode",
  "nonce",
]);
// The observed login re-entry added only `acr_values` to that OIDC set.
const RETURN_PARAMS = new Set([...CALLBACK_PARAMS, "acr_values"]);
export class FormError extends Error {
  constructor(reason = "form", status) {
    super(reason);
    this.name = "FormError";
    this.reason = reason;
    this.status = status;
  }
}
const fail = (reason, status) => {
  throw new FormError(reason, status);
};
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
    if (found.has(name)) fail();
    found.set(name, decode(match[2] ?? match[3] ?? match[4] ?? ""));
  }
  return found;
}
// Parses exactly one POST form with hidden fields only. Scripts and fallback
// controls are never executed; duplicates, extra forms and loose shapes refuse.
export function parseForm(html) {
  html = html.replace(/<(script|noscript)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "");
  if (/<(script|noscript|iframe|object|embed)\b/i.test(html)) fail();
  const forms = html.match(/<form\b[\s\S]*?<\/form\s*>/gi) ?? [];
  if (forms.length !== 1) fail("form-count");
  const raw = forms[0];
  const open = /^<form\b([^>]*)>/i.exec(raw);
  if (!open) fail();
  const form = attributes(open[1]);
  if ((form.get("method") ?? "").toLowerCase() !== "post") fail();
  const action = form.get("action");
  if (!action || action.length > 2048 || !/^https:\/\//i.test(action)) fail();
  const inputs = raw.match(/<input\b[^>]*>/gi) ?? [];
  if (!inputs.length || inputs.length > 32) fail();
  const fields = [];
  const names = new Set();
  let total = 0;
  for (const tag of inputs) {
    const item = attributes(tag.replace(/^<input\b/i, "").replace(/>$/, ""));
    if ((item.get("type") ?? "").toLowerCase() !== "hidden") fail();
    const name = item.get("name");
    const value = item.get("value");
    if (
      !name ||
      value === undefined ||
      !/^[A-Za-z0-9._~-]{1,200}$/.test(name) ||
      names.has(name) ||
      value.length > 16384
    )
      fail();
    names.add(name);
    fields.push([name, value]);
    total += name.length + value.length;
  }
  if (total > 64 * 1024) fail("form-fields");
  return { action, fields, names };
}
// Accepts only the pinned Jira OIDC form_post or the observed legacy cookie
// bridge with its exact action and one SetCookieModel value.
export function parsePageForm(html, callbacks) {
  const { action, fields, names } = parseForm(html);
  let target;
  try {
    target = new URL(action);
  } catch {
    fail();
  }
  if (
    target.protocol !== "https:" ||
    target.username ||
    target.password ||
    target.search ||
    target.hash
  )
    fail("form-action");
  const body = new URLSearchParams(fields).toString();
  if (target.href === COOKIE_SET_URL) {
    if (fields.length !== 1 || names.size !== 1 || !names.has("SetCookieModel"))
      fail("form-fields");
    return { kind: "handoff", body };
  }
  if (
    !callbacks.includes(target.href) ||
    !names.has("code") ||
    !names.has("state")
  )
    fail("form-action");
  return { kind: "oidc", action: target.href, body };
}
// The observed bridge response: 302, at least one legacy cookie and the exact
// modern authorize callback with server-supplied parameters and a pinned
// redirect_uri. The next request carries modern cookies only.
export function handoffTarget(response, base, origin, callbacks) {
  if (response.status !== 302) fail("http-status", response.status);
  const value = response.headers.get("location");
  if (!value) fail("redirect");
  let next;
  try {
    next = new URL(value, base);
  } catch {
    fail("redirect");
  }
  if (
    next.protocol !== "https:" ||
    next.username ||
    next.password ||
    next.hash ||
    next.origin !== origin ||
    next.pathname !== AUTHORIZE_CALLBACK
  )
    fail("redirect");
  const seen = new Set();
  for (const [key, item] of next.searchParams) {
    if (
      !CALLBACK_PARAMS.has(key) ||
      seen.has(key) ||
      !item ||
      item.length > 2048
    )
      fail("redirect");
    seen.add(key);
  }
  for (const key of CALLBACK_PARAMS) {
    if (!seen.has(key)) fail("redirect");
  }
  let callback;
  try {
    callback = new URL(next.searchParams.get("redirect_uri"));
  } catch {
    fail("redirect");
  }
  if (
    callback.protocol !== "https:" ||
    callback.username ||
    callback.password ||
    callback.hash ||
    !callbacks.includes(callback.origin + callback.pathname)
  )
    fail("redirect");
  return next;
}
// The second (post-reentry) bridge answer. Its exact wire shape has not been
// observed, so it is accepted only when it repeats the authorize request that
// was already validated on the modern side: an absolute HTTPS URL or the
// root-relative authorize path explicitly bound to that modern origin, the same
// state, nonce, client_id and pinned redirect_uri, no key outside the observed
// return set, and `acr_values` only when it repeats the authenticated reentry
// value. Absent, boundary, query and context refusals stay distinct fixed
// codes; no URL, parameter or value ever reaches them.
export function secondHandoffTarget(response, origin, expected, callbacks) {
  if (response.status !== 302) fail("http-status", response.status);
  const value = response.headers.get("location");
  if (!value) fail("handoff-missing");
  if (
    !(expected instanceof URL) ||
    expected.origin !== origin ||
    expected.pathname !== AUTHORIZE_CALLBACK
  )
    fail("handoff-context");
  if (
    typeof value !== "string" ||
    value.length > 2048 ||
    value.includes("\\") ||
    (!/^\/(?!\/)/.test(value) && !/^https:\/\//i.test(value))
  )
    fail("handoff-boundary");
  let next;
  try {
    // The root-relative form is resolved against the modern origin only
    // because `expected` already proved that origin in this transaction.
    next = new URL(value, origin);
  } catch {
    fail("handoff-boundary");
  }
  if (
    next.protocol !== "https:" ||
    next.username ||
    next.password ||
    next.hash ||
    next.origin !== origin ||
    next.pathname !== AUTHORIZE_CALLBACK
  )
    fail("handoff-boundary");
  const seen = new Map();
  for (const [key, item] of next.searchParams) {
    if (!RETURN_PARAMS.has(key) || seen.has(key) || !item || item.length > 2048)
      fail("handoff-query");
    seen.set(key, item);
  }
  for (const key of CALLBACK_PARAMS) {
    if (!seen.has(key)) fail("handoff-query");
  }
  for (const key of ["state", "nonce", "client_id", "redirect_uri"]) {
    if (seen.get(key) !== (expected.searchParams.get(key) ?? undefined))
      fail("handoff-context");
  }
  if (
    seen.has("acr_values") &&
    seen.get("acr_values") !==
      (expected.searchParams.get("acr_values") ?? undefined)
  )
    fail("handoff-context");
  let callback;
  try {
    callback = new URL(seen.get("redirect_uri"));
  } catch {
    fail("handoff-context");
  }
  if (
    callback.protocol !== "https:" ||
    callback.username ||
    callback.password ||
    callback.hash ||
    !callbacks.includes(callback.origin + callback.pathname)
  )
    fail("handoff-context");
  return next;
}
// The observed login re-entry returnUrl is the same authorize callback the
// handoff produced, either as an absolute HTTPS URL or as the root-relative
// path the server actually returned. Network-path (`//host`), a backslash,
// another origin or path, and altered or missing state/nonce/redirect_uri
// refuse. The caller forwards the raw string and resolves only for this check.
export function authorizeReturn(value, base, origin, expected) {
  if (typeof value !== "string" || !value || value.length > 2048) fail("page");
  if (!/^\/(?!\/)/.test(value) && !/^https:\/\//i.test(value)) fail("page");
  if (value.includes("\\")) fail("page");
  let next;
  try {
    next = new URL(value, base);
  } catch {
    fail("page");
  }
  if (
    next.protocol !== "https:" ||
    next.username ||
    next.password ||
    next.hash ||
    next.origin !== origin ||
    next.pathname !== AUTHORIZE_CALLBACK
  )
    fail("page");
  const seen = new Map();
  for (const [key, item] of next.searchParams) {
    if (!RETURN_PARAMS.has(key) || seen.has(key) || !item || item.length > 2048)
      fail("page");
    seen.set(key, item);
  }
  for (const key of CALLBACK_PARAMS) {
    if (!seen.has(key)) fail("page");
  }
  for (const key of ["state", "nonce", "redirect_uri", "client_id"]) {
    if (seen.get(key) !== (expected.searchParams.get(key) ?? undefined))
      fail("page");
  }
  return next;
}
