import { test } from "node:test";
import assert from "node:assert/strict";
import { searchIssues } from "../../scripts/jira_protocol/search.mjs";

test("search escapes terms, pages within bounds and reports visibility", async () => {
  const requests = [];
  const transport = {
    origin: "https://jira3.tcsbank.ru",
    async request(request) {
      requests.push(request);
      return {
        payload: {
          startAt: request.query.startAt,
          maxResults: 1,
          total: 2,
          issues: [
            {
              key: `LEL-${requests.length}`,
              fields: { summary: "x", status: { name: "New" } },
            },
          ],
        },
      };
    },
  };
  const result = await searchIssues(transport, {
    instance: "jira3",
    project: "LEL",
    terms: ['a"b'],
    pageSize: 1,
    maxPages: 1,
  });
  assert.match(requests[0].query.jql, /a\\"b/);
  assert.equal(result.visibility, "authenticated_user_only");
  assert.equal(result.results[0].completeness.reason, "page_limit");
  assert.equal(result.results[0].issues[0].summary, "x");
  assert.deepEqual(result.completeness, {
    comprehensive: false,
    incomplete_terms: 1,
  });
});
