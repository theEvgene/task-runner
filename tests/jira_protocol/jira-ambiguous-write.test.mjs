import assert from "node:assert/strict";
import test from "node:test";
import { JiraAmbiguousOutcome } from "../../scripts/jira_protocol/protocol.mjs";
import { createUnreadableMutationTransport } from "./helpers/ambiguous-write.mjs";

test("unreadable empty 2xx uses the real JiraTransport parsing path", async () => {
  const { transport, requests } = createUnreadableMutationTransport({
    status: 200,
    body: "",
  });
  await assert.rejects(
    transport.request({ method: "PUT", path: "/write", mutation: true }),
    JiraAmbiguousOutcome
  );
  assert.equal(requests.length, 1);
  assert.equal(new URL(requests[0].url).pathname, "/write");
});
