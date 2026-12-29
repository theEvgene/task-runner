import { parseWikiSettings, validateWikiIds } from "./t-jira-auth-idhub.mjs";
import { configFail } from "./t-jira-auth-local-util.mjs";
import { authDiagnostic, ManagedAuthError } from "./t-jira-auth-core.mjs";

export const grantFailure = Object.freeze({
  stage: "wiki-grant",
  reason: "config",
});
const providerFailure = Object.freeze({
  stage: "provider-startup",
  reason: "startup",
});

export function wikiReadError(error, started) {
  const failure = new ManagedAuthError(
    "WIKI_READ_FAILED",
    "Managed Wiki read failed"
  );
  failure.authDiagnostic = started
    ? (authDiagnostic(error?.detail) ?? providerFailure)
    : grantFailure;
  return failure;
}

// Bind a private service grant to the exact managed profile without changing
// its raw digest, OTP state, recovery claim or Jira session.
export function authorizedWikiSettings(grant, binding, idHub, ids) {
  return authorizedWikiRequest(grant, binding, idHub, ids).settings;
}

export function authorizedWikiRequest(grant, binding, idHub, ids, page) {
  validateWikiIds(ids);
  if (
    !idHub ||
    !grant ||
    Object.keys(grant).sort().join() !== "pages,profileSha256,service" ||
    grant.service !== "https://wiki.tcsbank.ru" ||
    grant.profileSha256 !== binding ||
    ids.length !== 3 ||
    !Array.isArray(grant.pages) ||
    grant.pages.length !== 3 ||
    !ids.every((id, i) => grant.pages[i] === id)
  )
    configFail();
  const origin = grant.service;
  if (page !== undefined && ![1, 2, 3].includes(page)) configFail();
  const wikiIds = page === undefined ? ids : [ids[page - 1]];
  const settings = parseWikiSettings({
    ...idHub,
    startUrl: origin + "/pages/viewpage.action?pageId=" + wikiIds[0],
    callbacks: [origin + "/plugins/servlet/samlsso/oidc"],
    landingPaths: [origin + "/pages/viewpage.action"],
    cookieNames: ["JSESSIONID"],
  });
  return { settings, wikiIds };
}
