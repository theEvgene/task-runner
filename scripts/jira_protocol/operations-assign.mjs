import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  confirmationDigest,
} from "./protocol.mjs";
import {
  assertIssueKey,
  getIssue,
  getIssueState,
} from "./operations-shared.mjs";

// The plan binds the live fields an assignee edit must not disturb. A changed
// status or parent after planning invalidates the confirmation digest.
const ASSIGN_BINDING_FIELDS = Object.freeze(["assignee", "status", "parent"]);

const ASSIGNEE_LOGIN = /^[a-z0-9._@-]+$/i;

function assigneeLogin(value) {
  if (typeof value === "string") return value;
  if (value && typeof value === "object") return value.name ?? null;
  return null;
}

function assignmentBinding(state) {
  const statusId = state?.fields?.status?.id;
  return {
    assignee: assigneeLogin(state?.fields?.assignee),
    statusId:
      typeof statusId === "string" || typeof statusId === "number"
        ? String(statusId)
        : null,
    parentKey:
      state?.fields?.parent?.key === undefined ||
      state?.fields?.parent?.key === null
        ? null
        : String(state.fields.parent.key),
  };
}

async function readAssignmentBinding(transport, key) {
  const state = await getIssueState(transport, key, ASSIGN_BINDING_FIELDS);
  const binding = assignmentBinding(state);
  if (state.fields.assignee !== null && !binding.assignee)
    throw new JiraProtocolError("issue state did not establish the assignee");
  if (!binding.statusId)
    throw new JiraProtocolError(
      "issue state readback did not report a status id"
    );
  return binding;
}

function assignmentRoute(transport) {
  // Legacy sessions carry the Atlassian form token; managed HTTP sessions are
  // tokenless and use the REST assignee resource instead.
  return transport?.managedAuth === true ? "managed" : "legacy";
}

async function mutateAssignment(transport, request) {
  try {
    return await transport.request(request);
  } catch (error) {
    // A rejected credential or permission (HTTP 401/403) was not applied.
    // The request reached Jira, so the receipt must still show dispatch.
    if (error instanceof JiraProtocolError && [401, 403].includes(error.status))
      error.notApplied = true;
    throw error;
  }
}

export async function assignIssue(transport, { issueKey, assignee, confirm }) {
  const key = assertIssueKey(issueKey);
  const login = String(assignee ?? "").trim();
  if (!ASSIGNEE_LOGIN.test(login))
    throw new JiraProtocolError("assignee must be a Jira login");
  const route = assignmentRoute(transport);
  const issue = await getIssue(transport, key);
  const current = await readAssignmentBinding(transport, key);
  const operation = {
    kind: "assign",
    route,
    issueKey: key,
    assignee: login,
    current,
  };
  const confirmation = confirmationDigest(operation);
  const plan = {
    operation,
    confirmation,
    issue: { key, id: Number(issue.id), isSubtask: Boolean(issue.isSubtask) },
  };
  if (confirm !== confirmation)
    return { state: "AwaitingConfirmation", ...plan };
  if (route === "legacy") {
    if (!transport.atlToken)
      throw new JiraProtocolError("JIRA_ATL_TOKEN is required for assignment");
    await mutateAssignment(transport, {
      path: "/secure/AssignIssue.jspa",
      query: {
        atl_token: transport.atlToken,
        id: issue.id,
        assignee: login,
      },
      expect: "text",
      mutation: true,
    });
  } else {
    await mutateAssignment(transport, {
      method: "PUT",
      path: `/rest/api/2/issue/${key}/assignee`,
      json: { name: login },
      expect: "text",
      mutation: true,
    });
  }
  let readback;
  try {
    readback = await getIssueState(transport, key, ASSIGN_BINDING_FIELDS);
  } catch (error) {
    throw new JiraAmbiguousOutcome("assignment readback failed", {
      cause: error,
    });
  }
  const observed = assignmentBinding(readback);
  if (observed.assignee !== login)
    throw new JiraAmbiguousOutcome(
      "assignment response could not be confirmed by issue readback"
    );
  if (
    observed.statusId !== current.statusId ||
    observed.parentKey !== current.parentKey
  )
    throw new JiraAmbiguousOutcome(
      "assignment readback observed a changed status or parent"
    );
  return {
    state: "Completed",
    ...plan,
    readback: {
      assignee: observed.assignee,
      statusId: observed.statusId,
      parentKey: observed.parentKey,
    },
  };
}
