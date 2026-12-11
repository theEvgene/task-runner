// Offline agent journey, no real account, login, secret, or network.
import { createSessionManager } from "./t-jira-auth-core.mjs";
import { managedTransport } from "./t-jira-auth-auto.mjs";
import {
  JiraAmbiguousOutcome,
  JiraTransport,
} from "./jira_protocol/protocol.mjs";
let saved,
  denied = false,
  logins = 0,
  writes = 0,
  calls = 0,
  verified = 0;
const manager = () => ({
  ...createSessionManager({
    vault: {
      load: () => saved,
      save: (x) => {
        saved = x;
      },
      invalidate: (id) => {
        if (saved?.id === id) saved = null;
      },
      exclusive: (fn) => fn(),
    },
    epoch: () => "fixture",
    binding: "fixture",
    account: "fixture",
    provider: async () => {
      logins++;
      denied = false;
      return { cookie: "fixture=synthetic" };
    },
    verify: async (options) =>
      (await new JiraTransport(options).request({ path: "/rest/api/2/myself" }))
        .payload.active === true,
    fetchImpl: async (_url, opts) => {
      if (opts.method === "POST") {
        writes++;
        denied = true;
        return new Response(null, { status: 401 });
      }
      if (denied) return new Response(null, { status: 401 });
      return new Response(
        JSON.stringify({ active: true, written: writes === 1 }),
        { status: 200 }
      );
    },
  }),
  automatic: true,
});
const read = { path: "/rest/api/2/issue/LEL-1" };
try {
  calls++;
  if (
    (await (await managedTransport(manager(), true)).request(read)).payload
      .active
  )
    verified++;
  calls++;
  if (
    (await (await managedTransport(manager(), true)).request(read)).payload
      .active &&
    logins === 1
  )
    verified++;
  denied = true;
  calls++;
  if (
    (await (await managedTransport(manager(), true)).request(read)).payload
      .active &&
    logins === 2
  )
    verified++;
  calls++;
  try {
    await (
      await managedTransport(manager())
    ).request({ method: "POST", path: read.path, mutation: true });
  } catch (error) {
    if (error instanceof JiraAmbiguousOutcome && writes === 1) verified++;
  }
  calls++;
  if (
    (await (await managedTransport(manager(), true)).request(read)).payload
      .written &&
    writes === 1
  )
    verified++;
} catch {
  /* Do not emit raw transport diagnostics. */
}
const result = {
  schema: "t-jira-auth-auto-eval/1",
  calls,
  expectedCalls: 5,
  verified,
  logins,
  writes,
  passed: verified === 5 && logins === 3 && writes === 1,
};
console.log(JSON.stringify(result));
if (!result.passed) process.exitCode = 1;
