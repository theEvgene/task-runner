import { COOKIE_NAMES } from "./t-jira-auth-cookies.mjs";
import { LEGACY_ORIGIN } from "./t-jira-auth-forms.mjs";
const SCHEMA = "t-jira-idhub/2";
export const JIRA_ORIGIN = "https://jira3.tcsbank.ru";
export const WIKI = "https://wiki.tcsbank.ru";
const CALLBACK = WIKI + "/plugins/servlet/samlsso/oidc";
const BASE_PATH = /^\/[A-Za-z0-9._~-]+(?:\/[A-Za-z0-9._~-]+)*$/;
export class IdHubError extends Error {
  constructor(code, message, detail) {
    super(message);
    this.name = "IdHubError";
    this.code = code;
    this.detail = detail;
  }
}
export const fail = (code, message, detail) => {
  throw new IdHubError(code, message, detail);
};
export const configFail = () =>
  fail("JIRA_AUTH_CONFIG", "Configure explicit ID Hub login descriptors");
export const isRecord = (value) =>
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
function exactServiceUrl(value, origin) {
  const url = absoluteUrl(value);
  if (url.origin !== origin || url.search || url.hash) configFail();
  return url.origin + url.pathname;
}
// The profile is an explicit per-install contract. Unknown keys, foreign
// origins and loose values refuse; no wire field is defaulted or guessed.
export function parseIdHubSettings(value) {
  return parseSettings(value, JIRA_ORIGIN);
}
export function parseSettings(value, origin) {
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
  if (start.origin !== origin || start.hash) configFail();
  if (
    !Array.isArray(value.idHubOrigins) ||
    !value.idHubOrigins.length ||
    value.idHubOrigins.length > 4
  )
    configFail();
  const origins = value.idHubOrigins.map((text) => {
    const url = absoluteUrl(text);
    if (
      url.origin !== text ||
      url.origin === JIRA_ORIGIN ||
      url.origin === WIKI
    )
      configFail();
    return url.origin;
  });
  if (
    new Set(origins).size !== origins.length ||
    origins.includes(LEGACY_ORIGIN)
  )
    configFail();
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
  const callbacks = value.callbacks.map((url) => exactServiceUrl(url, origin));
  const landingPaths = value.landingPaths.map((url) =>
    exactServiceUrl(url, origin)
  );
  if (
    new Set(callbacks).size !== callbacks.length ||
    new Set(landingPaths).size !== landingPaths.length
  )
    configFail();
  const names = value.cookieNames;
  if (
    origin === WIKI &&
    (callbacks.length !== 1 ||
      callbacks[0] !== CALLBACK ||
      names?.length !== 1 ||
      names[0] !== "JSESSIONID")
  )
    configFail();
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
