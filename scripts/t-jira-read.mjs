import { extractIssue } from "./jira_protocol/extract.mjs";
import { withNativeOperation } from "./t-jira-auth-pipe.mjs";
import { readCompactFields } from "./jira_protocol/read-fields.mjs";
import { searchIssues } from "./jira_protocol/search.mjs";
import { createReadExecutor } from "./jira_protocol/spirit-read.mjs";
import { findSiblingIssues } from "./jira_protocol/siblings.mjs";
import { discoverEditMeta } from "./jira_protocol/operations-edit.mjs";
import { ManagedAuthError } from "./t-jira-auth-core.mjs";

export function runRead(command, validated, makeTransport, env = process.env) {
  async function run() {
    if (command === "search" || command === "read-fields") {
      const transport = await createReadExecutor(makeTransport, { env });
      return command === "search"
        ? searchIssues(transport, validated)
        : readCompactFields(transport, {
            issueKey: validated.issueKey,
            fields: validated.fields.join(","),
          });
    }

    const transport = await makeTransport();
    if (command === "edit-meta") return discoverEditMeta(transport, validated);
    if (command !== "extract" && command !== "siblings")
      throw new Error("Unsupported Jira read");
    const result =
      command === "extract"
        ? await extractIssue(transport, validated.issueKey, {
            pageSize: validated.pageSize,
            maxPages: validated.maxPages,
          })
        : await findSiblingIssues(transport, validated);
    if (transport.authRequired) throw new ManagedAuthError();
    return result;
  }

  return env.T_JIRA_HTTP_AUTH === "managed" ? withNativeOperation(run) : run();
}
