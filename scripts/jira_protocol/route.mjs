import {
  JiraAmbiguousOutcome,
  JiraProtocolError,
  confirmationDigest,
} from "./protocol.mjs";
import {
  assertIssueKey,
  getIssueState,
  getIssueTransitions,
  validStatusId,
} from "./operations-shared.mjs";
import {
  ambiguousTarget,
  isFormFreeTransition,
  transitionIssue,
} from "./operations-transition.mjs";
import { toHandoffEvidence } from "./handoff.mjs";

export const ROUTE_MAX_STEPS = 10;

function observedStatus(result) {
  const raw = Number(result?.response?.status);
  return Number.isSafeInteger(raw) && raw >= 100 && raw <= 599
    ? raw
    : "unknown";
}

function observingTransport(transport, statuses) {
  return {
    origin: transport.origin,
    atlToken: transport.atlToken,
    request: async (request) => {
      const result = await transport.request(request);
      const key = `${String(request.method ?? "GET").toUpperCase()} ${String(request.path ?? "")}`;
      statuses.set(key, observedStatus(result));
      return result;
    },
  };
}

function statusFor(statuses, method, path) {
  return statuses.get(`${method} ${path}`) ?? "unknown";
}

function compactTransitions(transitions) {
  return (Array.isArray(transitions) ? transitions : []).map((item) => ({
    id: String(item?.id ?? ""),
    name: String(item?.name ?? ""),
    targetStatus: String(item?.targetStatus ?? ""),
    blockedByForm: item?.hasTransitionView !== false,
  }));
}

function normalizeStatusName(value) {
  return String(value ?? "")
    .replace(/[\t\n\f\r ]+/g, " ")
    .trim()
    .toLowerCase();
}

// A numeric status id needs no catalog lookup: the live issue transitions
// prove whether it is reachable. A name resolves against the full live status
// catalog, never against board membership, and must be unique after trimming,
// collapsing whitespace, and case-folding.
async function resolveTargetStatus(watched, rawStatus) {
  const input = String(rawStatus ?? "").trim();
  if (!input)
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  if (/^[1-9]\d*$/.test(input)) return { id: input, name: null, query: null };
  if (/^[0-9.\s]+$/.test(input))
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  const wanted = normalizeStatusName(input);
  if (!wanted)
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  const { payload } = await watched.request({
    path: "/rest/api/2/status",
  });
  if (!Array.isArray(payload))
    throw new JiraProtocolError("status catalog returned an unsupported body");
  const matched = payload.filter(
    (entry) =>
      entry &&
      typeof entry === "object" &&
      typeof entry.name === "string" &&
      normalizeStatusName(entry.name) === wanted
  );
  if (matched.length === 0)
    throw new JiraProtocolError(`no live status named "${input}"`);
  if (matched.length > 1) {
    const options = matched.map(
      (entry) => `${String(entry.id)} (${String(entry.name)})`
    );
    throw new JiraProtocolError(
      `ambiguous status name "${input}": ${options.join(", ")}`
    );
  }
  if (!validStatusId(matched[0].id))
    throw new JiraProtocolError(
      `status catalog entry for "${input}" did not report a positive status id`
    );
  return {
    id: String(matched[0].id),
    name: String(matched[0].name),
    query: input,
    statusCategory: matched[0].statusCategory?.key
      ? String(matched[0].statusCategory.key).toLowerCase()
      : null,
  };
}

// Read-only route plan from the current live state to a target status id or
// unambiguous live status name. No static workflow map and no board data are
// consulted: every edge comes from the issue-specific transitions actually
// returned for the current state. Board columns are only used by the explicit
// single-step `transition --target-column` path. Returns a Completed receipt
// when already in the target status, a plannable first step otherwise, and
// throws fail-closed when the route is unavailable or ambiguous.
export async function planTransitionRoute(transport, { issueKey, status }) {
  const key = assertIssueKey(issueKey);
  const rawTarget = String(status ?? "").trim();
  if (!rawTarget)
    throw new JiraProtocolError(
      "status must be a Jira status id or unambiguous status name"
    );
  const observed = new Map();
  const watched = observingTransport(transport, observed);
  const [state, discovered] = await Promise.all([
    getIssueState(watched, key),
    getIssueTransitions(watched, key),
  ]);
  const rawCurrentStatus = state.fields.status?.id;
  const currentName = String(state.fields.status?.name ?? "");
  if (!validStatusId(rawCurrentStatus))
    throw new JiraProtocolError("issue state did not report a status id");
  const currentStatus = String(rawCurrentStatus);
  const resolved = await resolveTargetStatus(watched, rawTarget);
  const target = resolved.id;
  const operation = {
    kind: "transition-to-status",
    issueKey: key,
    targetStatus: target,
    ...(resolved.query !== null
      ? { targetQuery: resolved.query, targetStatusName: resolved.name }
      : {}),
  };
  const issue = {
    key,
    id: Number(discovered.issue.id),
    currentStatus,
    currentStatusName: currentName,
  };
  if (currentStatus === target) {
    return {
      state: "Completed",
      operation,
      issue,
      target: {
        statusId: target,
        ...(resolved.name !== null ? { statusName: resolved.name } : {}),
      },
      steps: [],
      writes: 0,
      alreadyInStatus: true,
      handoff: [],
    };
  }
  const rawUsable = discovered.transitions.filter(isFormFreeTransition);
  const direct = rawUsable.filter(
    (item) => String(item.targetStatus) === target
  );
  let firstStep = null;
  let resolution = "live-stepwise";
  if (direct.length > 0) {
    if (direct.length > 1) throw ambiguousTarget(target, direct);
    firstStep = describeStep(direct[0]);
    resolution = "direct";
  } else if (rawUsable.length === 0) {
    const formed = (
      Array.isArray(discovered.transitions) ? discovered.transitions : []
    ).filter((item) => item && item.hasTransitionView !== false);
    if (formed.length > 0)
      throw new JiraProtocolError(
        "the only available transitions require a workflow form and are unsupported by this CLI"
      );
    throw new JiraProtocolError(
      `no transition is currently available from status ${currentStatus}`
    );
  } else if (rawUsable.length === 1) {
    if (
      String(rawUsable[0].targetStatus) === TRASHED_STATUS_ID &&
      target !== TRASHED_STATUS_ID
    )
      throw new JiraProtocolError(
        `no transition is currently available from status ${currentStatus}`
      );
    firstStep = describeStep(rawUsable[0]);
  } else {
    let currentStatusCategory = state.fields.status?.statusCategory?.key
      ? String(state.fields.status.statusCategory.key).toLowerCase()
      : null;
    let targetStatusCategory = resolved.statusCategory ?? null;
    let statusById = null;
    if (targetStatusCategory === null || currentStatusCategory === null) {
      statusById = await fetchStatusById(watched);
      if (targetStatusCategory === null) {
        targetStatusCategory =
          statusById.get(String(target))?.statusCategory ?? null;
      }
      if (currentStatusCategory === null) {
        currentStatusCategory =
          statusById.get(String(currentStatus))?.statusCategory ?? null;
      }
    }
    if (
      !statusById &&
      isConfirmedForwardMovement(currentStatusCategory, targetStatusCategory)
    ) {
      statusById = await fetchStatusById(watched);
    }
    const filtered = pruneBackwardTransitions(rawUsable, {
      target,
      visited: new Set([currentStatus]),
      currentStatusCategory,
      targetStatusCategory,
      statusById,
    });
    if (filtered.length === 1) {
      firstStep = describeStep(filtered[0]);
    } else {
      const options = rawUsable.map(
        (item) =>
          `${item.id} (${item.name ?? "unnamed"}) -> ${String(item.targetStatus)}`
      );
      throw new JiraProtocolError(
        `no direct transition to status ${target}; ambiguous next step: ${options.join(", ")}`
      );
    }
  }
  const plan = {
    operation,
    issue,
    target: {
      statusId: target,
      ...(resolved.name !== null ? { statusName: resolved.name } : {}),
      ...(resolved.query !== null ? { statusQuery: resolved.query } : {}),
      ...(resolved.statusCategory !== null &&
      resolved.statusCategory !== undefined
        ? { statusCategory: resolved.statusCategory }
        : {}),
    },
    current: { statusId: currentStatus, statusName: currentName },
    firstStep,
    routeResolution: resolution,
    available: compactTransitions(discovered.transitions),
    handoff: [
      toHandoffEvidence({
        stage: "route_state",
        method: "GET",
        path: `/rest/api/2/issue/${key}`,
        httpStatus: statusFor(observed, "GET", `/rest/api/2/issue/${key}`),
      }),
      toHandoffEvidence({
        stage: "route_detail",
        method: "GET",
        path: "/rest/greenhopper/1.0/xboard/issue/details.json",
        httpStatus: statusFor(
          observed,
          "GET",
          "/rest/greenhopper/1.0/xboard/issue/details.json"
        ),
      }),
      toHandoffEvidence({
        stage: "route_transitions",
        method: "GET",
        path: "/rest/greenhopper/1.0/xboard/issue/transitions.json",
        httpStatus: statusFor(
          observed,
          "GET",
          "/rest/greenhopper/1.0/xboard/issue/transitions.json"
        ),
      }),
      ...(resolved.query !== null
        ? [
            toHandoffEvidence({
              stage: "route_statuses",
              method: "GET",
              path: "/rest/api/2/status",
              httpStatus: statusFor(observed, "GET", "/rest/api/2/status"),
              note: "read-only name resolution; no write performed",
            }),
          ]
        : []),
    ],
  };
  return {
    state: "AwaitingConfirmation",
    ...plan,
    confirmation: confirmationDigest({ operation, firstStep, currentStatus }),
  };
}

const TRASHED_STATUS_ID = "10203";

const BACKWARD_OR_TRASH_PATTERN =
  /^(?:trash|trashed|cancelled|canceled|won't do|back to develop|ready to develop|reopen|rejected)$/i;

function isConfirmedForwardMovement(
  currentStatusCategory,
  targetStatusCategory
) {
  return (
    (targetStatusCategory === "done" &&
      (currentStatusCategory === "new" ||
        currentStatusCategory === "indeterminate")) ||
    (targetStatusCategory === "indeterminate" &&
      currentStatusCategory === "new")
  );
}

function buildStatusById(payload) {
  const map = new Map();
  if (!Array.isArray(payload)) return map;
  for (const entry of payload) {
    if (!entry || typeof entry !== "object" || !validStatusId(entry.id))
      continue;
    map.set(String(entry.id), {
      name: typeof entry.name === "string" ? entry.name : "",
      statusCategory: entry.statusCategory?.key
        ? String(entry.statusCategory.key).toLowerCase()
        : null,
    });
  }
  return map;
}

async function fetchStatusById(watched) {
  const { payload } = await watched.request({
    path: "/rest/api/2/status",
  });
  if (!Array.isArray(payload))
    throw new JiraProtocolError("status catalog returned an unsupported body");
  return buildStatusById(payload);
}

function pruneBackwardTransitions(
  usable,
  { target, visited, currentStatusCategory, targetStatusCategory, statusById }
) {
  if (
    !isConfirmedForwardMovement(currentStatusCategory, targetStatusCategory)
  ) {
    return usable;
  }
  const targetStr = String(target);
  const kept = [];
  for (const item of usable) {
    const itemTarget = String(item.targetStatus);
    if (itemTarget === targetStr) {
      kept.push(item);
      continue;
    }
    if (itemTarget === TRASHED_STATUS_ID && targetStr !== TRASHED_STATUS_ID) {
      continue;
    }
    if (visited && visited.has(itemTarget)) continue;
    const catalogEntry = statusById?.get(itemTarget);
    const transitionName = normalizeStatusName(item.name);
    const targetName = normalizeStatusName(
      item.targetStatusName || catalogEntry?.name || ""
    );
    if (
      BACKWARD_OR_TRASH_PATTERN.test(transitionName) ||
      (targetName && BACKWARD_OR_TRASH_PATTERN.test(targetName))
    ) {
      continue;
    }
    const rawCategory =
      item.targetStatusCategory?.key ??
      item.targetStatusCategory ??
      item.statusCategory?.key ??
      item.statusCategory ??
      catalogEntry?.statusCategory ??
      null;
    const itemCategory = rawCategory ? String(rawCategory).toLowerCase() : null;
    if (itemCategory === "done") {
      continue;
    }
    if (
      targetStatusCategory !== "done" &&
      (/\b(?:close|closed|done|resolve|resolved|complete|completed)\b/i.test(
        transitionName
      ) ||
        (targetName &&
          /\b(?:close|closed|done|resolve|resolved|complete|completed)\b/i.test(
            targetName
          )))
    ) {
      continue;
    }
    if (
      targetStatusCategory === "done" &&
      currentStatusCategory === "indeterminate"
    ) {
      if (
        itemCategory === "new" ||
        transitionName === "in progress" ||
        targetName === "in progress"
      ) {
        continue;
      }
    }
    if (itemCategory === null) {
      return [];
    }
    kept.push(item);
  }
  return kept;
}

// Status routes always dispatch through the Jira REST transition endpoint, so
// a step carries no board column even when the target status sits on a board.
function describeStep(transition) {
  return {
    transitionId: Number(transition.id),
    transitionName: String(transition.name ?? ""),
    targetStatus: String(transition.targetStatus),
    targetColumn: null,
    targetColumnName: null,
  };
}

// Confirmed multi-step executor. The confirmation digest binds the planned
// first step; every later step is re-discovered live and verified by the
// single-step transition readback before the next one starts. An unknown
// step outcome stops the route without an automatic retry.
export async function transitionToStatus(
  transport,
  {
    issueKey,
    status,
    confirm,
    maxSteps = ROUTE_MAX_STEPS,
    beforeStep = null,
    afterStep = null,
  }
) {
  const planned = await planTransitionRoute(transport, { issueKey, status });
  if (planned.state === "Completed") return planned;
  if (confirm !== planned.confirmation)
    return { state: "AwaitingConfirmation", ...planned };
  const limit = Number(maxSteps);
  if (!Number.isSafeInteger(limit) || limit < 1 || limit > ROUTE_MAX_STEPS)
    throw new JiraProtocolError(
      `max-steps must be an integer between 1 and ${ROUTE_MAX_STEPS}`
    );
  const steps = [];
  const visited = new Set([planned.current.statusId]);
  const stepObserved = new Map();
  const watched = observingTransport(transport, stepObserved);
  let statusById = null;
  for (let index = 0; index < limit; index += 1) {
    const live = await getIssueState(watched, planned.operation.issueKey);
    const liveStatus = live.fields.status?.id;
    if (!validStatusId(liveStatus))
      throw new JiraProtocolError("issue state did not report a status id");
    const current = String(liveStatus);
    if (index === 0 && current !== planned.current.statusId)
      throw new JiraProtocolError(
        "route state changed after confirmation; re-plan before writing"
      );
    if (current === planned.target.statusId) {
      return {
        state: "Completed",
        operation: planned.operation,
        issue: planned.issue,
        target: planned.target,
        steps,
        writes: steps.length,
        handoff: steps.flatMap((entry) => entry.handoff),
      };
    }
    if (visited.has(current) && steps.length > 0)
      throw new JiraProtocolError(
        `route revisited status ${current}; refusing a possible loop`
      );
    visited.add(current);
    const discovered = await getIssueTransitions(
      watched,
      planned.operation.issueKey
    );
    const rawUsable = discovered.transitions.filter(isFormFreeTransition);
    const direct = rawUsable.filter(
      (item) => String(item.targetStatus) === planned.target.statusId
    );
    let next;
    if (direct.length === 1) next = direct[0];
    else if (direct.length > 1)
      throw ambiguousTarget(planned.target.statusId, direct);
    else if (rawUsable.length === 0)
      throw new JiraProtocolError(
        `route stalled: no transition is available from status ${current}`
      );
    else if (rawUsable.length === 1) {
      if (
        String(rawUsable[0].targetStatus) === TRASHED_STATUS_ID &&
        planned.target.statusId !== TRASHED_STATUS_ID
      )
        throw new JiraProtocolError(
          `route stalled: no transition is available from status ${current}`
        );
      if (visited.has(String(rawUsable[0].targetStatus)))
        throw new JiraProtocolError(
          `route revisited status ${rawUsable[0].targetStatus}; refusing a possible loop`
        );
      next = rawUsable[0];
    } else {
      let currentStatusCategory = live.fields.status?.statusCategory?.key
        ? String(live.fields.status.statusCategory.key).toLowerCase()
        : null;
      let targetStatusCategory = planned.target.statusCategory ?? null;
      if (targetStatusCategory === null || currentStatusCategory === null) {
        if (!statusById) {
          statusById = await fetchStatusById(watched);
        }
        if (targetStatusCategory === null) {
          targetStatusCategory =
            statusById.get(String(planned.target.statusId))?.statusCategory ??
            null;
        }
        if (currentStatusCategory === null) {
          currentStatusCategory =
            statusById.get(String(current))?.statusCategory ?? null;
        }
      }
      if (
        !statusById &&
        isConfirmedForwardMovement(currentStatusCategory, targetStatusCategory)
      ) {
        statusById = await fetchStatusById(watched);
      }
      const filtered = pruneBackwardTransitions(rawUsable, {
        target: planned.target.statusId,
        visited,
        currentStatusCategory,
        targetStatusCategory,
        statusById,
      });
      if (filtered.length === 1) {
        next = filtered[0];
      } else {
        throw new JiraProtocolError(
          `route stalled: ambiguous next step from status ${current}`
        );
      }
    }
    const step = describeStep(next);
    if (
      index === 0 &&
      confirmationDigest(step) !== confirmationDigest(planned.firstStep)
    )
      throw new JiraProtocolError(
        "first route step changed after confirmation; re-plan before writing"
      );
    const from = current;
    if (beforeStep) await beforeStep({ index, step, fromStatus: from });
    let done;
    try {
      const preview = await transitionIssue(watched, {
        issueKey: planned.operation.issueKey,
        transitionId: step.transitionId,
        targetColumn: step.targetColumn,
        statusRoute: true,
        expectedTargetStatus: step.targetStatus,
      });
      if (preview.state !== "AwaitingConfirmation")
        throw new JiraProtocolError("single-step transition refused to plan");
      if (
        preview.operation.targetStatus !== step.targetStatus ||
        preview.operation.transitionName !== step.transitionName ||
        preview.operation.targetColumnName !== step.targetColumnName
      )
        throw new JiraProtocolError(
          "route step changed during planning; re-plan before writing"
        );
      done = await transitionIssue(watched, {
        issueKey: planned.operation.issueKey,
        transitionId: step.transitionId,
        targetColumn: step.targetColumn,
        statusRoute: true,
        expectedTargetStatus: step.targetStatus,
        confirm: preview.confirmation,
      });
    } catch (error) {
      if (error instanceof JiraAmbiguousOutcome)
        throw new JiraAmbiguousOutcome(
          `transition-to-status stopped after ${steps.length} verified step(s): step outcome is unknown; re-plan from the current status before any new run`,
          { cause: error }
        );
      throw error;
    }
    if (done.state !== "Completed")
      throw new JiraProtocolError("single-step transition refused to confirm");
    if (afterStep)
      await afterStep({
        index,
        step,
        fromStatus: from,
        toStatus: String(done.readback.statusId),
      });
    steps.push({
      transitionId: step.transitionId,
      transitionName: step.transitionName,
      fromStatus: from,
      toStatus: String(done.readback.statusId),
      handoff: [
        toHandoffEvidence({
          stage: "route_step",
          method: "POST",
          path: `/rest/api/2/issue/${planned.operation.issueKey}/transitions`,
          httpStatus: statusFor(
            stepObserved,
            "POST",
            `/rest/api/2/issue/${planned.operation.issueKey}/transitions`
          ),
        }),
        toHandoffEvidence({
          stage: "route_step_readback",
          method: "GET",
          path: `/rest/api/2/issue/${planned.operation.issueKey}`,
          httpStatus: statusFor(
            stepObserved,
            "GET",
            `/rest/api/2/issue/${planned.operation.issueKey}`
          ),
        }),
      ],
    });
  }
  const live = await getIssueState(watched, planned.operation.issueKey);
  const liveStatus = live.fields.status?.id;
  if (
    validStatusId(liveStatus) &&
    String(liveStatus) === planned.target.statusId
  ) {
    return {
      state: "Completed",
      operation: planned.operation,
      issue: planned.issue,
      target: planned.target,
      steps,
      writes: steps.length,
      handoff: steps.flatMap((entry) => entry.handoff),
    };
  }
  throw new JiraProtocolError(
    `route did not reach status ${planned.target.statusId} within ${limit} step(s)`
  );
}
