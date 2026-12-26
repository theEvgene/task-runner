import { JiraProtocolError } from "./protocol.mjs";
import { validStatusId } from "./operations-shared.mjs";

export const TRASHED_STATUS_ID = "10203";

const BACKWARD_OR_TRASH_PATTERN =
  /^(?:trash|trashed|cancelled|canceled|won't do|back to develop|ready to develop|reopen|rejected)$/i;

function normalizeStatusName(value) {
  return String(value ?? "")
    .trim()
    .replace(/\s+/g, " ")
    .toLowerCase();
}

export function isConfirmedForwardMovement(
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

export function buildStatusById(payload) {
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

export async function fetchStatusById(watched) {
  const { payload } = await watched.request({
    path: "/rest/api/2/status",
  });
  if (!Array.isArray(payload))
    throw new JiraProtocolError("status catalog returned an unsupported body");
  return buildStatusById(payload);
}

export function pruneBackwardTransitions(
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
