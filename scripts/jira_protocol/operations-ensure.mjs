import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  confirmationDigest,
} from "./protocol.mjs";
import {
  assertIssueKey,
  getIssueState,
  validStatusId,
} from "./operations-shared.mjs";
import { assignIssue } from "./operations-assign.mjs";
import {
  planTransitionRoute,
  transitionToStatus,
  ROUTE_MAX_STEPS,
} from "./route.mjs";
import { actualAssigneeLogin } from "./create-guards.mjs";

const ASSIGNEE_LOGIN = /^[a-z0-9._@-]+$/i;

function readbackOf(state) {
  return {
    statusId: state.statusId,
    statusName: state.statusName,
    assignee: state.assignee,
  };
}

export async function readEnsureState(transport, issueKey) {
  const key = assertIssueKey(issueKey);
  const issue = await getIssueState(transport, key, ["status", "assignee"]);
  const rawStatus = issue.fields?.status?.id;
  if (!validStatusId(rawStatus))
    throw new JiraProtocolError("issue state did not report a status id");
  const rawAssignee = issue.fields?.assignee;
  const assignee = actualAssigneeLogin(rawAssignee);
  if (rawAssignee !== null && rawAssignee !== undefined && !assignee)
    throw new JiraProtocolError("issue state did not establish the assignee");
  return {
    statusId: String(rawStatus),
    statusName: String(issue.fields?.status?.name ?? ""),
    assignee,
  };
}

export async function resolveSelfLogin(transport) {
  const { payload } = await transport.request({ path: "/rest/api/2/myself" });
  const login = typeof payload?.name === "string" ? payload.name.trim() : "";
  if (!login || !ASSIGNEE_LOGIN.test(login))
    throw new JiraProtocolError(
      "current user readback did not report a valid Jira login"
    );
  return login;
}

function normalizeEnsureAssignee(raw) {
  const text = String(raw ?? "").trim();
  if (!text) throw new JiraProtocolError("assignee must be a Jira login or me");
  if (text.toLowerCase() === "me") return { requested: "me", me: true };
  if (!ASSIGNEE_LOGIN.test(text))
    throw new JiraProtocolError("assignee must be a Jira login or me");
  return { requested: text, me: false };
}

function normalizeEnsureStatus(raw) {
  const text = String(raw ?? "").trim();
  if (!text)
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  if (/^[1-9]\d*$/.test(text)) return text;
  if (/^[0-9.\s]+$/.test(text))
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  return text;
}

export function ensurePlanConfirmation({ operation, assign, transition }) {
  return confirmationDigest({
    operation,
    ...(assign
      ? { assign: assign.operation, assignConfirmation: assign.confirmation }
      : {}),
    ...(transition
      ? {
          statusRoute: transition.operation,
          routeFirstStep: transition.firstStep,
          routeCurrentStatus: transition.current.statusId,
          statusConfirmation: transition.confirmation,
        }
      : {}),
  });
}

export function matchesEnsurePlan(plan) {
  if (!plan || plan.kind !== "ensure") return false;
  return (
    ensurePlanConfirmation({
      operation: plan.operation,
      assign: plan.assign ?? null,
      transition: plan.transition ?? null,
    }) === plan.confirmation
  );
}

function assertEnsureFinalReadback(plan, state) {
  const checks = {};
  if (plan.operation.status) {
    checks.statusMatched =
      state.statusId === plan.operation.status.targetStatusId;
    if (!checks.statusMatched)
      throw new JiraAmbiguousOutcome(
        "ensure final status readback does not match the planned target status",
        {
          issueKey: plan.operation.issueKey,
          verification: {
            ...checks,
            observedStatusId: state.statusId,
            targetStatusId: plan.operation.status.targetStatusId,
          },
        }
      );
  }
  if (plan.operation.assignee) {
    checks.assigneeMatched =
      state.assignee === plan.operation.assignee.resolved;
    if (!checks.assigneeMatched)
      throw new JiraAmbiguousOutcome(
        "ensure final assignee readback does not match the resolved assignee",
        {
          issueKey: plan.operation.issueKey,
          verification: {
            ...checks,
            observedAssignee: state.assignee,
            targetAssignee: plan.operation.assignee.resolved,
          },
        }
      );
  }
  return checks;
}

export async function planEnsure(transport, { issueKey, assignee, status }) {
  const key = assertIssueKey(issueKey);
  if (assignee === undefined && status === undefined)
    throw new JiraProtocolError("ensure requires --assignee and/or --status");
  const assigneeInput =
    assignee === undefined ? null : normalizeEnsureAssignee(assignee);
  const rawStatus =
    status === undefined ? undefined : normalizeEnsureStatus(status);

  const current = await readEnsureState(transport, key);
  const skipped = [];
  const actionNames = [];
  let resolvedAssignee = null;
  let assign = null;
  if (assigneeInput) {
    resolvedAssignee = assigneeInput.me
      ? await resolveSelfLogin(transport)
      : assigneeInput.requested;
    if (current.assignee === resolvedAssignee) {
      skipped.push({
        kind: "assign",
        reason: "already-assigned",
        assignee: resolvedAssignee,
      });
    } else {
      const preview = await assignIssue(transport, {
        issueKey: key,
        assignee: resolvedAssignee,
      });
      if (preview.state !== "AwaitingConfirmation")
        throw new JiraProtocolError("assignment plan changed during planning");
      assign = {
        assignee: resolvedAssignee,
        operation: preview.operation,
        confirmation: preview.confirmation,
      };
      actionNames.push("assign");
    }
  }

  let transition = null;
  let targetStatusId = null;
  if (rawStatus !== undefined) {
    const route = await planTransitionRoute(transport, {
      issueKey: key,
      status: rawStatus,
    });
    if (!route?.target?.statusId)
      throw new JiraProtocolError(
        "status route did not resolve a target status id"
      );
    targetStatusId = String(route.target.statusId);
    if (route.state === "Completed") {
      skipped.push({
        kind: "transition",
        reason: "already-in-status",
        statusId: targetStatusId,
        ...(route.target.statusName !== undefined
          ? { statusName: route.target.statusName }
          : {}),
      });
    } else if (route.state === "AwaitingConfirmation") {
      transition = {
        requestedStatus: rawStatus,
        targetStatusId,
        ...(route.target.statusName !== undefined
          ? { statusName: route.target.statusName }
          : {}),
        operation: route.operation,
        confirmation: route.confirmation,
        current: {
          statusId: route.current.statusId,
          statusName: route.current.statusName,
        },
        firstStep: route.firstStep,
        routeResolution: route.routeResolution,
      };
      actionNames.push("transition");
    } else {
      throw new JiraProtocolError(
        "status route returned an unsupported planning state"
      );
    }
  }

  const operation = {
    kind: "ensure",
    issueKey: key,
    assignee: assigneeInput
      ? { requested: assigneeInput.requested, resolved: resolvedAssignee }
      : null,
    status:
      rawStatus !== undefined ? { requested: rawStatus, targetStatusId } : null,
    actions: actionNames,
  };

  if (actionNames.length === 0) {
    return {
      state: "Completed",
      operation,
      issue: { key },
      readback: readbackOf(current),
      actions: [],
      skipped,
      writes: 0,
      alreadySatisfied: true,
    };
  }

  const confirmation = ensurePlanConfirmation({
    operation,
    assign,
    transition,
  });
  return {
    state: "AwaitingConfirmation",
    operation,
    issue: { key },
    current: readbackOf(current),
    actions: actionNames,
    skipped,
    confirmation,
    ...(assign ? { assign } : {}),
    ...(transition ? { transition } : {}),
  };
}

export async function confirmEnsure(transport, plan, { record, read }) {
  if (!matchesEnsurePlan(plan))
    return {
      state: "Stale",
      preDispatch: true,
      message:
        "Ensure plan no longer matches its confirmed digest; create a new operation.",
      next_actions: [],
    };
  return await executeEnsure(transport, plan, { record, read });
}

export async function executeEnsure(transport, plan, { record, read }) {
  const operation = plan.operation;
  const key = operation.issueKey;
  const executed = [];
  const skipped = plan.skipped ?? [];
  const routeSteps = [];
  const handoff = [];
  let writes = 0;

  if (plan.assign) {
    const existing = await read("ensure-assign-result");
    if (existing) {
      executed.push({
        kind: "assign",
        state: "Completed",
        assignee: existing.readback?.assignee ?? plan.assign.assignee,
        resumed: true,
      });
    } else {
      await record("ensure-assign-intent", {
        issueKey: key,
        assignee: plan.assign.assignee,
      });
      const result = await assignIssue(transport, {
        issueKey: key,
        assignee: plan.assign.assignee,
        confirm: plan.assign.confirmation,
      });
      if (
        result.state !== "Completed" ||
        result.readback?.assignee !== plan.assign.assignee
      )
        throw new JiraProtocolError(
          "assignment plan changed before step; create a new operation"
        );
      await record("ensure-assign-result", {
        state: "Completed",
        readback: result.readback,
      });
      writes += 1;
      executed.push({
        kind: "assign",
        state: "Completed",
        assignee: result.readback.assignee,
        statusId: result.readback.statusId,
      });
    }
  }

  if (plan.transition) {
    const existing = await read("ensure-transition-result");
    if (existing) {
      routeSteps.push(...(existing.steps ?? []));
      executed.push({
        kind: "transition",
        state: "Completed",
        targetStatusId: plan.transition.targetStatusId,
        resumed: true,
      });
    } else {
      const result = await transitionToStatus(transport, {
        issueKey: key,
        status: plan.transition.requestedStatus,
        confirm: plan.transition.confirmation,
        beforeStep: async ({ index, step, fromStatus }) => {
          await record(`ensure-step-${index}-intent`, {
            index,
            fromStatus,
            transitionId: step.transitionId,
            targetStatus: step.targetStatus,
          });
        },
        afterStep: async ({ index, step, fromStatus, toStatus }) => {
          await record(`ensure-step-${index}-result`, {
            index,
            fromStatus,
            toStatus,
            transitionId: step.transitionId,
          });
        },
      });
      if (result.state === "AwaitingConfirmation")
        throw new JiraProtocolError(
          "status route changed before step; create a new operation"
        );
      if (result.state !== "Completed")
        throw new JiraProtocolError("status route was not completed");
      routeSteps.push(...(result.steps ?? []));
      handoff.push(...(result.handoff ?? []));
      writes += Number.isSafeInteger(result.writes)
        ? result.writes
        : (result.steps?.length ?? 0);
      await record("ensure-transition-result", {
        state: "Completed",
        targetStatusId: plan.transition.targetStatusId,
        writes: result.writes ?? 0,
        steps: result.steps ?? [],
      });
      executed.push({
        kind: "transition",
        state: "Completed",
        targetStatusId: plan.transition.targetStatusId,
        steps: result.steps?.length ?? 0,
      });
    }
  }

  const live = await readEnsureState(transport, key);
  assertEnsureFinalReadback(plan, live);
  return {
    state: "Completed",
    operation,
    confirmation: plan.confirmation,
    issue: { key },
    readback: readbackOf(live),
    actions: executed,
    skipped,
    ...(routeSteps.length ? { steps: routeSteps } : {}),
    ...(handoff.length ? { handoff } : {}),
    writes,
  };
}

export async function ensureStatus(id, readOptional) {
  if (!(await readOptional("claim")))
    return { op_id: id, state: "AwaitingConfirmation" };
  const steps = [];
  for (let index = 0; index < ROUTE_MAX_STEPS; index += 1) {
    const step = await readOptional(`ensure-step-${index}-result`);
    if (!step) break;
    steps.push(step);
  }
  const [assignResult, transitionResult] = await Promise.all([
    readOptional("ensure-assign-result"),
    readOptional("ensure-transition-result"),
  ]);
  return {
    op_id: id,
    state: "Unknown",
    ...(assignResult?.readback?.assignee
      ? { assignee: assignResult.readback.assignee }
      : {}),
    ...(transitionResult ? { transition: transitionResult } : {}),
    ...(steps.length ? { steps } : {}),
    next_actions: [{ kind: "resume", argv: ["resume", "--op-id", id] }],
  };
}

export async function reconcileEnsure(
  transport,
  plan,
  { record, read, local }
) {
  if (!matchesEnsurePlan(plan))
    return {
      ...local,
      message:
        "Ensure plan no longer matches its confirmed digest; create a new operation.",
    };
  const operation = plan.operation;
  const key = operation.issueKey;
  let live = await readEnsureState(transport, key);
  const assignResult = await read("ensure-assign-result");
  const assignIntent = await read("ensure-assign-intent");
  const transitionResult = await read("ensure-transition-result");
  const stepResults = [];
  const pendingTransitionIntents = [];
  let highestStepIndex = -1;
  for (let index = 0; index < ROUTE_MAX_STEPS; index += 1) {
    const result = await read(`ensure-step-${index}-result`);
    const intent = await read(`ensure-step-${index}-intent`);
    if (result) {
      stepResults.push(result);
      highestStepIndex = Math.max(highestStepIndex, index);
    }
    if (intent && !result) pendingTransitionIntents.push(intent);
  }
  const recordedTransitionSteps = transitionResult?.steps ?? stepResults;
  const executed = [];
  const skipped = plan.skipped ?? [];
  let writes = 0;

  const assignSatisfied = () =>
    !operation.assignee || live.assignee === operation.assignee.resolved;
  const statusSatisfied = () =>
    !operation.status || live.statusId === operation.status.targetStatusId;

  if (!assignSatisfied()) {
    if (!plan.assign)
      return {
        ...local,
        observation: {
          assignee: live.assignee,
          expectedAssignee: operation.assignee?.resolved ?? null,
          statusId: live.statusId,
        },
        message: "Readback does not match the resolved assignee.",
      };
    if (assignResult || assignIntent)
      return {
        ...local,
        observation: {
          assignee: live.assignee,
          expectedAssignee: plan.assign.assignee,
          statusId: live.statusId,
        },
        message:
          "Readback does not establish assignment attribution; never replay the assignment.",
      };
    await record("ensure-assign-intent", {
      issueKey: key,
      assignee: plan.assign.assignee,
      resumed: true,
    });
    const result = await assignIssue(transport, {
      issueKey: key,
      assignee: plan.assign.assignee,
      confirm: plan.assign.confirmation,
    });
    if (
      result.state !== "Completed" ||
      result.readback?.assignee !== plan.assign.assignee
    )
      return {
        ...local,
        observation: {
          assignee: live.assignee,
          expectedAssignee: plan.assign.assignee,
          statusId: live.statusId,
        },
        message:
          "Assignment plan no longer matches live state; create a new operation.",
      };
    await record("ensure-assign-result", {
      state: "Completed",
      readback: result.readback,
    });
    writes += 1;
    executed.push({
      kind: "assign",
      state: "Completed",
      assignee: result.readback.assignee,
      resumed: true,
    });
    live = await readEnsureState(transport, key);
  } else if (plan.assign) {
    executed.push({
      kind: "assign",
      state: "Completed",
      assignee: live.assignee,
      ...(assignResult ? {} : { resolvedByReadback: true }),
    });
  }

  if (
    !statusSatisfied() &&
    plan.transition &&
    (!assignResult || assignSatisfied())
  ) {
    if (transitionResult)
      return {
        ...local,
        observation: {
          statusId: live.statusId,
          targetStatusId: plan.transition.targetStatusId,
          assignee: live.assignee,
        },
        message:
          "Readback does not match the recorded transition result; never replay the transition.",
      };
    if (pendingTransitionIntents.length)
      return {
        ...local,
        observation: {
          statusId: live.statusId,
          targetStatusId: plan.transition.targetStatusId,
          assignee: live.assignee,
          pendingTransition: pendingTransitionIntents[0],
        },
        message:
          "Transition outcome is unknown; never replay a transition without readback proof.",
      };
    // A new route loses the confirmed route's direction and visited statuses.
    // Resume can only finish directly at the digest-bound goal.
    const goal = operation.status.targetStatusId;
    const needsApproval = {
      ...local,
      next_actions: [],
      message: "Create and confirm a new ensure operation for this route.",
    };
    const lastStep = stepResults.at(-1);
    if (
      plan.transition.targetStatusId !== goal ||
      highestStepIndex + 1 >= ROUTE_MAX_STEPS ||
      (lastStep && lastStep.toStatus !== live.statusId)
    )
      return needsApproval;
    let requestedStatus = plan.transition.requestedStatus;
    let confirmation = plan.transition.confirmation;
    if (lastStep || live.statusId !== plan.transition.current.statusId) {
      const fresh = await planTransitionRoute(transport, {
        issueKey: key,
        status: plan.transition.targetStatusId,
      });
      if (fresh.state === "Completed") {
        live = await readEnsureState(transport, key);
        if (assignSatisfied() && statusSatisfied())
          return {
            state: "Completed",
            operation,
            confirmation: plan.confirmation,
            issue: { key },
            readback: readbackOf(live),
            actions: executed,
            skipped,
            writes,
            reconciliation: { verified: true, state: "success" },
          };
      }
      if (fresh.state !== "AwaitingConfirmation")
        return {
          ...local,
          observation: {
            statusId: live.statusId,
            targetStatusId: plan.transition.targetStatusId,
            assignee: live.assignee,
          },
          message:
            "Status route could not be re-planned from the current status.",
        };
      if (
        fresh.current.statusId !== live.statusId ||
        fresh.firstStep.targetStatus !== goal
      )
        return needsApproval;
      requestedStatus = goal;
      confirmation = fresh.confirmation;
    } else if (plan.transition.firstStep.targetStatus !== goal)
      return needsApproval;
    const stepBase = highestStepIndex + 1;
    const result = await transitionToStatus(transport, {
      issueKey: key,
      status: requestedStatus,
      confirm: confirmation,
      maxSteps: 1,
      beforeStep: async ({ index, step, fromStatus }) => {
        if (step.targetStatus !== goal)
          throw new JiraProtocolError(needsApproval.message);
        await record(`ensure-step-${stepBase + index}-intent`, {
          index: stepBase + index,
          fromStatus,
          transitionId: step.transitionId,
          targetStatus: step.targetStatus,
          resumed: true,
        });
      },
      afterStep: async ({ index, step, fromStatus, toStatus }) => {
        await record(`ensure-step-${stepBase + index}-result`, {
          index: stepBase + index,
          fromStatus,
          toStatus,
          transitionId: step.transitionId,
        });
      },
    });
    if (result.state !== "Completed")
      return {
        ...local,
        observation: {
          statusId: live.statusId,
          targetStatusId: plan.transition.targetStatusId,
          assignee: live.assignee,
        },
        message:
          "Status route did not complete; no further write was attempted.",
      };
    writes += Number.isSafeInteger(result.writes)
      ? result.writes
      : (result.steps?.length ?? 0);
    recordedTransitionSteps.push(...(result.steps ?? []));
    await record("ensure-transition-result", {
      state: "Completed",
      targetStatusId: plan.transition.targetStatusId,
      writes: result.writes ?? 0,
      steps: result.steps ?? [],
    });
    executed.push({
      kind: "transition",
      state: "Completed",
      targetStatusId: plan.transition.targetStatusId,
      steps: result.steps?.length ?? 0,
      resumed: true,
    });
    live = await readEnsureState(transport, key);
  } else if (plan.transition && statusSatisfied()) {
    executed.push({
      kind: "transition",
      state: "Completed",
      targetStatusId: plan.transition.targetStatusId,
      ...(transitionResult ? {} : { resolvedByReadback: true }),
    });
  }

  if (assignSatisfied() && statusSatisfied()) {
    assertEnsureFinalReadback(plan, live);
    return {
      state: "Completed",
      operation,
      confirmation: plan.confirmation,
      issue: { key },
      readback: readbackOf(live),
      actions: executed,
      skipped,
      ...(recordedTransitionSteps.length
        ? { steps: recordedTransitionSteps }
        : {}),
      writes,
      reconciliation: { verified: true, state: "success" },
    };
  }
  return {
    ...local,
    observation: {
      statusId: live.statusId,
      targetStatusId: operation.status?.targetStatusId ?? null,
      assignee: live.assignee,
      expectedAssignee: operation.assignee?.resolved ?? null,
    },
    message:
      "Readback does not establish the requested state; operation stays unknown.",
  };
}
