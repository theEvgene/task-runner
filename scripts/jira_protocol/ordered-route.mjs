import { JiraProtocolError } from "./protocol.mjs";
import { getIssueState, validStatusId } from "./operations-shared.mjs";
import { planTransition, transitionIssue } from "./operations-transition.mjs";
import { planTransitionRoute } from "./route.mjs";

function stoppedAfter(steps, error) {
  if (steps.length === 0) return error;
  return new JiraProtocolError(
    `ordered route stopped after ${steps.length} verified step(s): ${error.message}`,
    { cause: error }
  );
}

export async function executeOrderedRoute(
  transport,
  { issueKey, currentStatus, targets, firstConfirmation },
  { beforeStep, afterStep }
) {
  const steps = [];
  let expected = String(currentStatus);
  for (let index = 0; index < targets.length; index += 1) {
    const targetStatus = targets[index];
    const state = await getIssueState(transport, issueKey);
    const currentStatus = state.fields.status?.id;
    if (!validStatusId(currentStatus) || String(currentStatus) !== expected)
      throw new JiraProtocolError("ordered route status changed before step");
    let route;
    try {
      route = await planTransitionRoute(transport, {
        issueKey,
        status: targetStatus,
      });
    } catch (error) {
      throw stoppedAfter(steps, error);
    }
    if (
      route.state !== "AwaitingConfirmation" ||
      route.routeResolution !== "direct" ||
      route.current.statusId !== expected ||
      route.target.statusId !== targetStatus ||
      route.firstStep.targetStatus !== targetStatus
    ) {
      throw stoppedAfter(
        steps,
        new JiraProtocolError(
          "ordered route requires a direct transition from the expected status"
        )
      );
    }
    const { transitionId, targetColumn } = route.firstStep;
    const input = {
      issueKey,
      transitionId,
      targetColumn,
      statusRoute: true,
      expectedTargetStatus: targetStatus,
    };
    let plan;
    try {
      plan = await planTransition(transport, input);
    } catch (error) {
      throw stoppedAfter(steps, error);
    }
    if (
      plan.operation.targetStatus !== targetStatus ||
      plan.operation.transitionName !== route.firstStep.transitionName ||
      plan.operation.targetColumnName !== route.firstStep.targetColumnName ||
      (index === 0 && plan.confirmation !== firstConfirmation)
    )
      throw stoppedAfter(
        steps,
        new JiraProtocolError(
          "ordered route transition changed during planning"
        )
      );
    await beforeStep(index, {
      fromStatus: expected,
      targetStatus,
      transitionId,
      targetColumn,
    });
    const done = await transitionIssue(transport, {
      ...input,
      confirm: plan.confirmation,
    });
    if (done.state !== "Completed" || done.readback?.statusId !== targetStatus)
      throw new JiraProtocolError("ordered route transition was not verified");
    const step = {
      statusId: done.readback.statusId,
      fromStatus: expected,
      targetStatus,
      transitionId,
      targetColumn,
    };
    await afterStep(index, step);
    steps.push(step);
    expected = targetStatus;
  }
  return steps;
}
