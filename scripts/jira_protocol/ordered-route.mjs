import { JiraProtocolError } from "./protocol.mjs";
import { getIssueState } from "./operations-shared.mjs";
import { planTransition, transitionIssue } from "./operations-transition.mjs";
import { planTransitionRoute } from "./route.mjs";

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
    if (String(state.fields.status?.id ?? "") !== expected)
      throw new JiraProtocolError("ordered route status changed before step");
    const route = await planTransitionRoute(transport, {
      issueKey,
      status: targetStatus,
    });
    if (
      route.state !== "AwaitingConfirmation" ||
      route.routeResolution !== "direct" ||
      route.current.statusId !== expected ||
      route.target.statusId !== targetStatus ||
      route.firstStep.targetStatus !== targetStatus
    )
      throw new JiraProtocolError(
        "ordered route requires a direct transition from the expected status"
      );
    const { transitionId, targetColumn } = route.firstStep;
    const input = { issueKey, transitionId, targetColumn };
    const plan = await planTransition(transport, input);
    if (
      plan.operation.targetStatus !== targetStatus ||
      plan.operation.transitionName !== route.firstStep.transitionName ||
      plan.operation.targetColumnName !== route.firstStep.targetColumnName ||
      (index === 0 && plan.confirmation !== firstConfirmation)
    )
      throw new JiraProtocolError(
        "ordered route transition changed during planning"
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
