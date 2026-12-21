// Thin transport wrapper: authenticate before work; only explicit read commands
// may retry one GET/HEAD. Mutation and ambiguous-outcome semantics stay intact.
import { JiraTransport } from "./jira_protocol/protocol.mjs";
import { recordTimingEvent } from "./t_jira/timings.mjs";

export async function managedTransport(manager, readOnly = false) {
  if (!manager.automatic) {
    const client = new JiraTransport(manager.options());
    // Managed HTTP is tokenless; operations that would otherwise require the
    // legacy Atlassian form token select their managed route from this marker.
    client.managedAuth = true;
    return serialClient(client);
  }
  let loginUsed = false,
    retried = false;
  async function options() {
    try {
      return manager.options();
    } catch (error) {
      if (
        !manager.automatic ||
        loginUsed ||
        error.code !== "JIRA_AUTH_REQUIRED"
      )
        throw error;
      loginUsed = true;
      await manager.login({ reuse: true });
      return manager.options();
    }
  }
  let current = new JiraTransport(await options());
  return serialClient({
    managedAuth: true,
    get origin() {
      return current.origin;
    },
    get atlToken() {
      return current.atlToken;
    },
    get authRequired() {
      return current.authRequired;
    },
    async request(request) {
      try {
        return await current.request(request);
      } catch (error) {
        if (
          !manager.automatic ||
          !readOnly ||
          loginUsed ||
          retried ||
          request.mutation ||
          !["GET", "HEAD"].includes(request.method ?? "GET") ||
          error.code !== "JIRA_AUTH_REQUIRED"
        )
          throw error;
        retried = true;
        recordTimingEvent({
          action_type: "jira:retry:get",
          stage: "retry",
          tool: "t-jira",
          host: process.env.T_OPERATION_HOST ?? "lenovo",
          started_at: new Date().toISOString(),
          duration_ms: 0,
          outcome: "ok",
        });
        current = new JiraTransport(await options());
        return current.request(request);
      }
    },
  });
}

function serialClient(client) {
  // FIFO Promise queue: one managed request at a time for single and batch
  // plan, confirm, check and recovery. A rejected request still releases the
  // queue and rejects its own caller; getters keep the client receiver.
  let queue = Promise.resolve();
  return new Proxy(client, {
    get(target, key) {
      if (key !== "request") return Reflect.get(target, key, target);
      return (request) => {
        const next = queue.then(() => target.request(request));
        queue = next.catch(() => {});
        return next;
      };
    },
  });
}
