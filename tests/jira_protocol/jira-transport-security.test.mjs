import assert from "node:assert/strict";
import test from "node:test";
import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  JiraTransport,
} from "../../scripts/jira_protocol/protocol.mjs";
import { createUnreadableMutationTransport } from "./helpers/ambiguous-write.mjs";

const ORIGIN = "http://127.0.0.1:9123";

function transport(fetchImpl, { token = "fixture-token" } = {}) {
  return new JiraTransport({
    origin: ORIGIN,
    token,
    allowTestOrigin: true,
    fetchImpl,
  });
}

test("post-write redirects and unreadable bodies retain unknown outcome", async () => {
  const redirecting = transport(
    async () =>
      new Response(null, { status: 303, headers: { location: "/missing" } })
  );
  await assert.rejects(
    redirecting.request({ method: "POST", path: "/write", mutation: true }),
    JiraAmbiguousOutcome
  );
  const broken = createUnreadableMutationTransport({ brokenBody: true })
    .transport;
  await assert.rejects(
    broken.request({ method: "POST", path: "/write", mutation: true }),
    JiraAmbiguousOutcome
  );
});

test("reads never follow a redirect and never resend the Bearer token", async () => {
  const calls = [];
  const guarded = transport(async (url, options) => {
    calls.push({ url: String(url), options });
    return new Response(null, {
      status: 302,
      headers: { location: "/redirected" },
    });
  });

  await assert.rejects(guarded.request({ path: "/start" }), JiraProtocolError);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].options.redirect, "manual");
  assert.equal(
    calls[0].options.headers.authorization,
    "Bearer fixture-token"
  );
  assert.equal("cookie" in calls[0].options.headers, false);
});

test("transport refuses foreign redirect targets and foreign final origins", async () => {
  const redirectCalls = [];
  const redirecting = transport(async (url, options) => {
    redirectCalls.push({ url: String(url), options });
    return new Response(null, {
      status: 302,
      headers: { location: "https://foreign.invalid/stolen" },
    });
  });
  await assert.rejects(
    redirecting.request({ path: "/start" }),
    /redirected the read/
  );
  assert.equal(redirectCalls.length, 1);
  await assert.rejects(
    redirecting.request({ method: "POST", path: "/start", mutation: true }),
    JiraAmbiguousOutcome
  );

  const foreign = new Response(JSON.stringify({ ok: true }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
  Object.defineProperty(foreign, "url", {
    value: "https://foreign.invalid/rest/api/2/issue/LEL-42",
  });
  const finalOrigin = transport(async () => foreign);
  await assert.rejects(
    finalOrigin.request({ path: "/rest/api/2/issue/LEL-42" }),
    /response came from another origin/
  );
});

test("transport refuses an absolute foreign request before sending the token", async () => {
  let called = false;
  const pinned = transport(async () => {
    called = true;
    return Response.json({});
  });
  await assert.rejects(
    pinned.request({ path: "https://foreign.invalid/steal" }),
    /request URL must stay on the configured origin/
  );
  assert.equal(called, false);
});

test("token provider failure happens before any dispatch and stays unambiguous", async () => {
  let called = false;
  const pending = new JiraTransport({
    origin: ORIGIN,
    token: undefined,
    tokenProvider: async () => {
      throw Object.assign(new Error("token unavailable"), {
        code: "JIRA_TOKEN_FAILED",
      });
    },
    allowTestOrigin: true,
    fetchImpl: async () => {
      called = true;
      return Response.json({});
    },
  });
  await assert.rejects(
    pending.request({ method: "POST", path: "/write", mutation: true }),
    (error) => {
      assert.equal(error.code, "JIRA_TOKEN_FAILED");
      assert.equal(error instanceof JiraAmbiguousOutcome, false);
      return true;
    }
  );
  assert.equal(called, false);
});


test("explicit session writes are not replayed by redirect", async () => {
  for (const status of [301,302,307,308]) {
    let calls=0;
    const client=new JiraTransport({cookie:"JSESSIONID=fixture",fetchImpl:async()=>{
      calls++;
      return new Response(null,{status,headers:{location:"/next"}});
    }});
    await assert.rejects(client.request({method:"PUT",path:"/write",mutation:true}),JiraAmbiguousOutcome);
    assert.equal(calls,1);
  }
});
