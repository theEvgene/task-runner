import test from "node:test";
import assert from "node:assert/strict";
import {
  planComment,
  prepareComment,
  dispatchComment,
  reconcileComment,
} from "../../scripts/jira_protocol/operations-comment.mjs";

test("structured comment plans locally and verifies one dispatch by returned id", async () => {
  const input = {
    issueKey: "LEL-123",
    fragments: [
      { type: "text", text: "See " },
      { type: "link", label: "work", url: "https://example.com/a" },
      { type: "text", text: ": done" },
    ],
  };
  const plan = planComment(input);
  assert.match(plan.body, /\[work\|https:\/\/example.com\/a\]: done$/);
  assert.throws(() =>
    planComment({
      issueKey: "LEL-1",
      fragments: [{ type: "text", text: "https://example.com" }],
    })
  );
  let saved;
  let posts = 0;
  const transport = {
    request: async (r) => {
      if (r.method === "POST") {
        posts++;
        saved = { id: "12", body: r.json.body };
        return { payload: { id: "12" } };
      }
      if (r.path.endsWith("/comment"))
        return {
          payload: {
            startAt: 0,
            total: saved ? 1 : 0,
            comments: saved ? [saved] : [],
          },
        };
      return { payload: { key: "LEL-123", fields: {} } };
    },
  };
  const prepared = await prepareComment(transport, input);
  assert.equal((await dispatchComment(transport, prepared)).commentId, "12");
  assert.equal((await reconcileComment(transport, prepared)).state, "unknown");
  assert.equal(posts, 1);
});
