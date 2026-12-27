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

const KNOWN_STATUS_CATEGORIES = new Set(["new", "indeterminate", "done"]);

export function normalizeStatusCategory(raw) {
  const key = raw && typeof raw === "object" ? raw.key : raw;
  if (typeof key !== "string") return null;
  const lower = key.trim().toLowerCase();
  return KNOWN_STATUS_CATEGORIES.has(lower) ? lower : null;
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
      statusCategory: normalizeStatusCategory(entry.statusCategory),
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

export async function indirectCandidates(
  watched,
  catalog,
  usable,
  { target, current, visited }
) {
  const sole = usable.length === 1 ? usable[0] : null;
  const category = normalizeStatusCategory(
    sole?.targetStatusCategory ?? sole?.statusCategory
  );
  if (category === "done")
    throw new JiraProtocolError(
      `refusing transition to non-target terminal status ${sole.targetStatus}`
    );

  const statusById = (catalog.byId ??= await fetchStatusById(watched));
  if (sole && !category) {
    const fallback = statusById.get(String(sole.targetStatus))?.statusCategory;
    if (fallback !== "new" && fallback !== "indeterminate")
      throw new JiraProtocolError(
        `refusing transition to non-target terminal status ${sole.targetStatus}`
      );
  }
  const currentStatusCategory =
    normalizeStatusCategory(current.statusCategory) ??
    statusById.get(String(current.id))?.statusCategory;
  const targetStatusCategory = statusById.get(target)?.statusCategory;
  // Planning and execution share this route-local cache. Reaching the
  // target category does not end forward intent until the target is reached.
  catalog.forward ||= isConfirmedForwardMovement(
    currentStatusCategory,
    targetStatusCategory
  );
  const filtered = pruneBackwardTransitions(usable, {
    target,
    visited,
    currentStatusCategory,
    targetStatusCategory,
    forward: catalog.forward,
    statusById,
  });
  if (sole && !filtered.length)
    throw new JiraProtocolError(
      `refusing indirect transition to status ${sole.targetStatus} on route to ${target}`
    );
  return filtered;
}

export function pruneBackwardTransitions(
  usable,
  { target, visited, currentStatusCategory, targetStatusCategory, statusById, forward }
) {
  const normalizedCurrentCategory = normalizeStatusCategory(
    currentStatusCategory
  );
  const normalizedTargetCategory =
    normalizeStatusCategory(targetStatusCategory);
  if (
    !forward &&
    !isConfirmedForwardMovement(
      normalizedCurrentCategory,
      normalizedTargetCategory
    )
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
    const itemCategory = normalizeStatusCategory(rawCategory);
    if (
      itemCategory === "done" ||
      (normalizedCurrentCategory === "indeterminate" && itemCategory === "new")
    ) {
      continue;
    }
    if (
      normalizedTargetCategory !== "done" &&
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
      normalizedTargetCategory === "done" &&
      normalizedCurrentCategory === "indeterminate"
    ) {
      if (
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
