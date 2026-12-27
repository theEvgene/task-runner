import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  confirmationDigest,
} from "./protocol.mjs";
import {
  CONTRACT,
  TRASHED_STATUS_ID,
  assertIssueKey,
  boardData,
  getIssueState,
  getIssueTransitions,
  integer,
  validStatusId,
} from "./operations-shared.mjs";

export function isFormFreeTransition(transition) {
  return (
    transition?.hasTransitionView === false &&
    validStatusId(transition.id) &&
    validStatusId(transition.targetStatus)
  );
}

export function ambiguousTarget(target, transitions) {
  const options = transitions.map(
    (item) => `${item.id} (${item.name ?? "unnamed"})`
  );
  return new JiraProtocolError(
    `several transitions reach status ${target}: ${options.join(", ")}; use transition with an explicit transition id only when the status maps to a board column`
  );
}

function transitionInteger(value, name) {
  if (!validStatusId(value))
    throw new JiraProtocolError(`${name} must be a positive integer`);
  return integer(value, name);
}

// A status route dispatches the observed issue transition through the Jira
// REST endpoint and never consults board data. An explicit board column keeps
// the legacy GreenHopper transitionAndRank path and its board checks.
export async function planTransition(
  transport,
  {
    issueKey,
    transitionId,
    targetColumn,
    statusRoute = false,
    requireUniqueTarget = false,
    expectedTargetStatus,
    validateChoice,
  }
) {
  const key = assertIssueKey(issueKey);
  const selectedTransitionId = transitionInteger(transitionId, "transition-id");
  const hasColumn = targetColumn !== null;
  if (statusRoute && hasColumn)
    throw new JiraProtocolError(
      "status route must not carry a board target column"
    );
  const selectedTargetColumn = hasColumn
    ? transitionInteger(targetColumn, "target-column")
    : null;
  const [discovered, board] = await Promise.all([
    getIssueTransitions(transport, key),
    hasColumn ? boardData(transport) : null,
  ]);
  const { issue, transitions } = discovered;
  const transition = transitions.find(
    (item) =>
      validStatusId(item?.id) && Number(item.id) === selectedTransitionId
  );
  const choiceTarget = expectedTargetStatus ?? transition?.targetStatus;
  if ((statusRoute || requireUniqueTarget) && validStatusId(choiceTarget)) {
    const target = String(choiceTarget);
    const candidates = transitions.filter(
      (item) =>
        isFormFreeTransition(item) && String(item.targetStatus) === target
    );
    if (candidates.length > 1) throw ambiguousTarget(target, candidates);
  }
  if (!transition)
    throw new JiraProtocolError("transition is not currently available");
  if (transition.hasTransitionView !== false)
    throw new JiraProtocolError(
      "transition requires a workflow form and is unsupported by this CLI"
    );
  if (!validStatusId(transition.targetStatus))
    throw new JiraProtocolError(
      "transition is not currently available: Jira returned no valid target status id"
    );
  if (statusRoute && validateChoice) await validateChoice(discovered, transition);
  const targetStatus = String(transition.targetStatus);
  let column = null;
  if (hasColumn) {
    column = board.columnsData.columns.find(
      (item) =>
        validStatusId(item?.id) && Number(item.id) === selectedTargetColumn
    );
    if (!column)
      throw new JiraProtocolError(
        `target column is not on board ${CONTRACT.rapidViewId}`
      );
    if (
      !Array.isArray(column.statusIds) ||
      !column.statusIds.some(
        (id) => validStatusId(id) && String(id) === targetStatus
      )
    )
      throw new JiraProtocolError(
        "target column does not contain the transition target status"
      );
  } else if (!statusRoute && targetStatus !== TRASHED_STATUS_ID) {
    // Legacy stored plans may omit a column only for the off-board Trashed
    // transition. Every other column-free transition must opt into the
    // status route explicitly.
    throw new JiraProtocolError(
      `target column is required unless transitioning directly to off-board Trashed status ${TRASHED_STATUS_ID}`
    );
  }
  const operation = {
    kind: "transition",
    issueKey: key,
    transitionId: selectedTransitionId,
    transitionName: String(transition.name ?? ""),
    targetColumn: selectedTargetColumn,
    targetColumnName: column ? String(column.name ?? "") : null,
    targetStatus,
  };
  return {
    operation,
    confirmation: confirmationDigest(operation),
    issue: {
      key,
      id: Number(issue.id),
      isSubtask: Boolean(issue.isSubtask),
    },
    transition: {
      id: selectedTransitionId,
      name: transition.name,
      targetStatus: String(transition.targetStatus),
    },
    column: column ? { id: selectedTargetColumn, name: column.name } : null,
  };
}

export async function transitionIssue(transport, input) {
  const plan = await planTransition(transport, input);
  if (input.confirm !== plan.confirmation)
    return { state: "AwaitingConfirmation", ...plan };
  if (plan.column === null) {
    await transport.request({
      method: "POST",
      path: `/rest/api/2/issue/${plan.issue.key}/transitions`,
      json: {
        transition: { id: String(plan.transition.id) },
      },
      expect: "text",
      mutation: true,
    });
  } else {
    await transport.request({
      method: "PUT",
      path: "/rest/greenhopper/1.0/xboard/transitionAndRank",
      json: {
        rapidViewId: CONTRACT.rapidViewId,
        issueKeys: [plan.issue.key],
        targetColumn: plan.column.id,
        selectedTransitionId: plan.transition.id,
      },
      mutation: true,
    });
  }
  let readback;
  try {
    readback = await getIssueState(transport, plan.issue.key);
  } catch (error) {
    throw new JiraAmbiguousOutcome("transition readback failed", {
      cause: error,
    });
  }
  const readbackStatus = readback.fields.status?.id;
  if (
    !validStatusId(readbackStatus) ||
    String(readbackStatus) !== plan.transition.targetStatus
  )
    throw new JiraAmbiguousOutcome(
      "transition response could not be confirmed by issue readback"
    );
  return {
    state: "Completed",
    ...plan,
    readback: { statusId: String(readbackStatus) },
  };
}
