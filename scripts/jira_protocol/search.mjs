import { JiraProtocolError } from "./protocol.mjs";

export const DEFAULT_STATUSES = [
  "New",
  "Discovery",
  "Analysis",
  "Analysis complete",
];
const quote = (value) =>
  `"${value.replaceAll("\\", "\\\\").replaceAll('"', '\\"')}"`;
const nonempty = (value) =>
  typeof value === "string" && value.trim().length > 0;

// The transport owns authentication and the allowed Jira origin. Search results
// reflect only issues visible to its authenticated user.
export async function searchIssues(
  transport,
  {
    instance,
    project,
    terms,
    statuses = DEFAULT_STATUSES,
    includeDescription = false,
    pageSize = 20,
    maxPages = 5,
  } = {}
) {
  if (
    instance !== "jira3" ||
    !transport ||
    (new URL(transport.origin).hostname !== "jira3.tcsbank.ru" &&
      !["localhost", "127.0.0.1", "[::1]"].includes(
        new URL(transport.origin).hostname
      ))
  )
    throw new JiraProtocolError(
      "instance must be jira3 and match the configured transport"
    );
  if (
    !nonempty(project) ||
    !Array.isArray(terms) ||
    !terms.length ||
    !terms.every(nonempty) ||
    !Array.isArray(statuses) ||
    !statuses.length ||
    !statuses.every(nonempty)
  )
    throw new JiraProtocolError(
      "project, terms and statuses must be non-empty strings"
    );
  if (
    typeof includeDescription !== "boolean" ||
    !Number.isInteger(pageSize) ||
    pageSize < 1 ||
    pageSize > 100 ||
    !Number.isInteger(maxPages) ||
    maxPages < 1 ||
    maxPages > 100
  )
    throw new JiraProtocolError("invalid search bounds or description option");
  const fields = [
    "summary",
    "status",
    "issuetype",
    "assignee",
    ...(includeDescription ? ["description"] : []),
  ];
  const results = [];
  for (const term of terms) {
    const jql = `project = ${quote(project)} AND status in (${statuses.map(quote).join(", ")}) AND text ~ ${quote(term)}`;
    const issues = [],
      seen = new Set();
    let total = null,
      reason = null,
      pages = 0;
    while (pages < maxPages) {
      const startAt = issues.length;
      const page = typeof transport.searchPage === "function"
        ? await transport.searchPage({ jql, startAt, maxResults: pageSize, fields })
        : (await transport.request({
            path: "/rest/api/2/search",
            query: { jql, startAt, maxResults: pageSize, fields: fields.join(",") },
          })).payload;
      pages++;
      if (
        !page ||
        !Array.isArray(page.issues) ||
        page.startAt !== startAt ||
        !Number.isInteger(page.total) ||
        page.total < 0 ||
        !Number.isInteger(page.maxResults) ||
        page.maxResults < 1 ||
        page.issues.length > page.maxResults ||
        startAt + page.issues.length > page.total ||
        (total !== null && total !== page.total)
      ) {
        reason = "invalid_or_changed_pagination";
        break;
      }
      total = page.total;
      for (const issue of page.issues) {
        if (
          !nonempty(issue?.key) ||
          seen.has(issue.key) ||
          !issue.fields ||
          typeof issue.fields !== "object"
        ) {
          reason = "invalid_or_duplicate_issue";
          break;
        }
        seen.add(issue.key);
        const f = issue.fields;
        const item = {
          key: issue.key,
          link: `${transport.origin}/browse/${encodeURIComponent(issue.key)}`,
          summary: f.summary ?? null,
          status: f.status?.name ?? null,
          issueType: f.issuetype?.name ?? null,
          assignee: f.assignee?.name ?? null,
        };
        if (includeDescription) item.description = f.description ?? null;
        issues.push(item);
      }
      if (reason || issues.length === total) break;
      if (!page.issues.length) {
        reason = "empty_page";
        break;
      }
    }
    if (!reason && issues.length !== total) reason = "page_limit";
    results.push({
      term,
      jql,
      issues,
      completeness: {
        complete: reason === null,
        reason,
        total,
        collected: issues.length,
        pages,
      },
    });
  }
  const incompleteTerms = results.filter(
    ({ completeness }) => !completeness.complete
  ).length;
  return {
    instance,
    project,
    statuses,
    visibility: "authenticated_user_only",
    results,
    completeness: {
      comprehensive: incompleteTerms === 0,
      incomplete_terms: incompleteTerms,
    },
  };
}
