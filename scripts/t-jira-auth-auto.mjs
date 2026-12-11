// Thin transport wrapper: authenticate before work; only explicit read commands
// may retry one GET/HEAD. Mutation and ambiguous-outcome semantics stay intact.
import { JiraTransport } from "./jira_protocol/protocol.mjs";

export async function managedTransport(manager, readOnly = false) {
  if (!manager.automatic) return new JiraTransport(manager.options());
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
  return {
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
        current = new JiraTransport(await options());
        return current.request(request);
      }
    },
  };
}
