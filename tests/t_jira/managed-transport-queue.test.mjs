import test from "node:test";
import assert from "node:assert/strict";
import { managedTransport } from "../../scripts/t-jira-auth-auto.mjs";
import { ManagedAuthError } from "../../scripts/t-jira-auth-core.mjs";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
} from "../../scripts/jira_protocol/protocol.mjs";
import { assignIssue } from "../../scripts/jira_protocol/operations-assign.mjs";

// Loopback test origin: JiraTransport only allows it with allowTestOrigin.
const ORIGIN = "http://127.0.0.1:8099";
const write = {
  method: "POST",
  path: "/rest/api/2/issue/LEL-1/comment",
  json: { body: "fixture comment" },
  mutation: true,
};

const tick = (ms = 2) => new Promise((resolve) => setTimeout(resolve, ms));
const json = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

// True when a fetch start is observed before every earlier fetch settled.
function overlaps(events) {
  let open = 0;
  for (const event of events) {
    open += event.type === "start" ? 1 : -1;
    if (open > 1) return true;
  }
  return false;
}

function attempts(state, method) {
  return state.attempts.filter((entry) => entry.method === method);
}

// Minimal managed-auth manager: the fixture owns session validity, the login
// count and the observable fetch sequence. No vault, LAN, or real Jira.
function session({
  respond,
  automatic = true,
  atlToken = "fixture-atl-token",
} = {}) {
  const state = {
    expired: false,
    logins: 0,
    attempts: [],
    events: [],
  };
  const fetchImpl = async (url, init = {}) => {
    const method = String(init.method ?? "GET").toUpperCase();
    const path = url.pathname;
    state.events.push({ type: "start", method, path });
    if (state.expired) {
      state.events.push({ type: "end", method, path, status: 401 });
      state.attempts.push({ method, path, status: 401 });
      throw new ManagedAuthError("JIRA_AUTH_REQUIRED");
    }
    const response = await respond({ method, path, state, init });
    state.events.push({ type: "end", method, path, status: response.status });
    state.attempts.push({ method, path, status: response.status });
    return response;
  };
  const manager = {
    automatic,
    options: () => {
      if (state.expired) throw new ManagedAuthError("JIRA_AUTH_REQUIRED");
      return {
        origin: ORIGIN,
        allowTestOrigin: true,
        cookie: "fixture=synthetic",
        ...(atlToken ? { atlToken } : {}),
        fetchImpl,
      };
    },
    login: async () => {
      state.logins += 1;
      state.expired = false;
      return { ok: true, outcome: "authenticated", verified: true };
    },
  };
  return { manager, state };
}

const slowOk = async ({ path }) => {
  await tick();
  return json({ path });
};

test("overlapping reads renew once and stay FIFO", async () => {
  const { manager, state } = session({ respond: slowOk });
  const transport = await managedTransport(manager, true);
  state.expired = true;
  const settled = await Promise.allSettled(
    ["alpha", "beta", "gamma"].map((name) =>
      transport.request({ path: `/rest/api/2/${name}` })
    )
  );
  assert.deepEqual(
    settled.map((entry) => entry.status),
    ["fulfilled", "fulfilled", "fulfilled"]
  );
  assert.equal(state.logins, 1);
  const succeeded = state.attempts
    .filter((entry) => entry.status === 200)
    .map((entry) => entry.path);
  assert.deepEqual(succeeded, [
    "/rest/api/2/alpha",
    "/rest/api/2/beta",
    "/rest/api/2/gamma",
  ]);
  assert.equal(overlaps(state.events), false);
});

for (const automatic of [true, false])
  test(`rejection releases the queue (automatic=${automatic})`, async () => {
    const { manager, state } = session({
      automatic,
      respond: async ({ path }) => {
        await tick();
        return path.endsWith("/denied")
          ? new Response("fixture failure", { status: 500 })
          : json({ path });
      },
    });
    const transport = await managedTransport(manager, true);
    const settled = await Promise.allSettled([
      transport.request({ path: "/rest/api/2/first" }),
      transport.request({ path: "/rest/api/2/denied" }),
      transport.request({ path: "/rest/api/2/last" }),
    ]);
    assert.deepEqual(
      settled.map((entry) => entry.status),
      ["fulfilled", "rejected", "fulfilled"]
    );
    assert.ok(settled[1].reason instanceof JiraProtocolError);
    assert.equal(settled[1].reason.status, 500);
    const after = await transport.request({ path: "/rest/api/2/after" });
    assert.equal(after.payload.path, "/rest/api/2/after");
    assert.deepEqual(
      state.attempts.map((entry) => entry.path),
      [
        "/rest/api/2/first",
        "/rest/api/2/denied",
        "/rest/api/2/last",
        "/rest/api/2/after",
      ]
    );
    assert.equal(overlaps(state.events), false);
  });

test("a mutation that loses authorization is reported once, not replayed", async () => {
  const { manager, state } = session({ respond: slowOk });
  const transport = await managedTransport(manager);
  state.expired = true;
  const settled = await Promise.allSettled([
    transport.request(write),
    transport.request({ path: "/rest/api/2/myself" }),
    transport.request({ path: "/rest/api/2/issue/LEL-1" }),
  ]);
  assert.equal(settled[0].status, "rejected");
  assert.ok(settled[0].reason instanceof JiraAmbiguousOutcome);
  assert.equal(settled[0].reason.code, "JIRA_AUTH_REQUIRED");
  // A read-write transport never silently retries after auth loss.
  assert.deepEqual(
    settled.slice(1).map((entry) => entry.status),
    ["rejected", "rejected"]
  );
  assert.equal(state.logins, 0);
  const posts = attempts(state, "POST");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].path, write.path);
  assert.equal(overlaps(state.events), false);

  // Recovery through the read-only route renews once and never replays the
  // recorded mutation attempt.
  const reader = await managedTransport(manager, true);
  const recovered = await reader.request({ path: "/rest/api/2/myself" });
  assert.equal(recovered.payload.path, "/rest/api/2/myself");
  assert.equal(state.logins, 1);
  assert.equal(attempts(state, "POST").length, 1);
});

test("a mutation queued behind a read is sent once, in order", async () => {
  const { manager, state } = session({ respond: slowOk });
  const transport = await managedTransport(manager);
  const [read, mutation] = await Promise.allSettled([
    transport.request({ path: "/rest/api/2/myself" }),
    transport.request(write),
  ]);
  assert.equal(read.status, "fulfilled");
  assert.equal(mutation.status, "fulfilled");
  assert.deepEqual(
    state.attempts.map((entry) => `${entry.method} ${entry.path}`),
    ["GET /rest/api/2/myself", `POST ${write.path}`]
  );
  assert.equal(state.logins, 0);
  assert.equal(overlaps(state.events), false);
});

test("plan reads without mutation and confirm mutates exactly once", async () => {
  const assigned = { current: "old.user" };
  const { manager, state } = session({
    atlToken: null,
    respond: async ({ path, method, init }) => {
      await tick();
      if (path === "/rest/greenhopper/1.0/xboard/issue/details.json")
        return json({ key: "LEL-1", id: 10001, isSubtask: false });
      if (path === "/rest/api/2/issue/LEL-1")
        return json({
          key: "LEL-1",
          fields: {
            status: { id: "10206" },
            assignee: { name: assigned.current },
          },
        });
      if (method === "PUT" && path === "/rest/api/2/issue/LEL-1/assignee") {
        assigned.current = JSON.parse(init.body).name;
        return new Response(null, { status: 204 });
      }
      return new Response("unexpected fixture request", { status: 404 });
    },
  });
  const assignments = () =>
    state.attempts.filter(
      (entry) => entry.path === "/rest/api/2/issue/LEL-1/assignee"
    );
  const reader = await managedTransport(manager, true);
  assert.equal(reader.origin, ORIGIN);
  assert.equal(reader.atlToken, undefined);
  assert.equal(reader.managedAuth, true);
  const plan = await assignIssue(reader, {
    issueKey: "LEL-1",
    assignee: "fixture",
  });
  assert.equal(plan.state, "AwaitingConfirmation");
  assert.equal(typeof plan.confirmation, "string");
  assert.equal(plan.operation.route, "managed");
  assert.equal(assignments().length, 0);

  const refused = await assignIssue(reader, {
    issueKey: "LEL-1",
    assignee: "fixture",
    confirm: "0".repeat(64),
  });
  assert.equal(refused.state, "AwaitingConfirmation");
  assert.equal(assignments().length, 0);

  const writer = await managedTransport(manager);
  const done = await assignIssue(writer, {
    issueKey: "LEL-1",
    assignee: "fixture",
    confirm: plan.confirmation,
  });
  assert.equal(done.state, "Completed");
  assert.equal(done.readback.assignee, "fixture");
  assert.equal(assignments().length, 1);
  assert.equal(assignments()[0].method, "PUT");
  assert.equal(assignments()[0].status, 204);
});
