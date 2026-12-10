// Authoritative per-host cookie state for the shipped ID Hub provider. Every
// scope is a separate in-memory jar; a Domain attribute outside the response
// host is dropped, so no server can widen a scope. Nothing is written to disk.
export const COOKIE_NAMES = new Set([
  "JSESSIONID",
  "JiraSDSamlssoLoginV2",
  "atlassian.xsrf.token",
]);
const isRecord = (value) =>
  !!value && typeof value === "object" && !Array.isArray(value);
function cookieApplies(domain, host) {
  if (typeof domain !== "string") return false;
  const lower = domain.toLowerCase();
  return lower === host || (lower.startsWith(".") && host.endsWith(lower));
}
// Only the canonical Jira host context, only the configured observed names,
// all required. XSRF token/header mapping is not guessed: the caller receives
// the cookie header and nothing else.
export function cookieHeader(
  cookies,
  names,
  origin = "https://jira3.tcsbank.ru"
) {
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
function defaultPath(pathname) {
  const index = pathname.lastIndexOf("/");
  return index <= 0 ? "/" : pathname.slice(0, index);
}
export function storeCookies(jar, url, list) {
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
export function liveCookies(jar, url) {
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
export function sortedHeader(cookies) {
  return cookies
    .sort(
      (a, b) =>
        b.path.length - a.path.length ||
        (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
    )
    .map((cookie) => `${cookie.name}=${cookie.value}`)
    .join("; ");
}
