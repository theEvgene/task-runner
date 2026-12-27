import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { planTransitionRoute } from "../../scripts/jira_protocol/route.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

const issueKey = "LEL-42";
const statuses = [
  ["10217", "In Progress", "indeterminate"],
  ["10218", "Review", "indeterminate"],
  ["10206", "To Do", "new"],
  ["10001", "Done", "done"],
].map(([id, name, key]) => ({ id, name, statusCategory: { key } }));

function soleTransition(name, targetStatus) {
  const edge = { id: 41, name, targetStatus, hasTransitionView: false };
  return {
    async request({ path, method = "GET" }) {
      assert.equal(method, "GET");
      if (path.endsWith("/issue/details.json"))
        return { payload: { key: issueKey, id: 42 } };
      if (path.endsWith("/issue/transitions.json"))
        return { payload: { issueId: 42, transitions: [edge] } };
      if (path === "/rest/api/2/status") return { payload: statuses };
      assert.equal(path, `/rest/api/2/issue/${issueKey}`);
      return { payload: { key: issueKey, fields: { status: statuses[0] } } };
    },
  };
}

test("planning rejects a sole self-loop between same-category endpoints", async () => {
  await assert.rejects(
    planTransitionRoute(soleTransition("Continue", "10217"), {
      issueKey,
      status: "10218",
    }),
    /revisited status 10217.*possible loop/
  );
});

test("planTarget suggests --via when the sole indirect step is Reopen", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-reopen-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const transport = soleTransition("Reopen", "10206");
  const options = { issueKey, status: "10001" };
  await assert.rejects(
    planTransitionRoute(transport, options),
    /refusing indirect transition to status 10206/
  );
  await assert.rejects(
    operationStore(dir).planTarget("reopen", transport, options),
    /No direct transition to target.*--via.*--status/
  );
});
