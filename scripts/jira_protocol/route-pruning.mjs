import { JiraProtocolError } from "./protocol.mjs";
import { validStatusId } from "./operations-shared.mjs";

export const TRASHED_STATUS_ID = "10203";

const BACKWARD_OR_TRASH_PATTERN =
  /^(?:trash|trashed|cancelled|canceled|won't do|ready to develop(?:ment)?|reopen|rejected)$/i;

const RETURN_ACTION =
  /^(?:(?:go |send |move |roll )?back to|return to|revert to|reset|reopen|reject)\b/;

export function normalizeStatusName(value) {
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
    const id = String(entry.id);
    if (!map.has(id)) map.set(id, []);
    map.get(id).push(entry);
  }
  return map;
}

// Keep all rows until an ID is needed. A conflict elsewhere in the catalog
// cannot make an otherwise unambiguous route unsafe.
export function checkedStatus(rows, id, inline = [], destination = false) {
  const names = new Set();
  const categories = new Set();
  function collect(entry) {
    const name = typeof entry.name === "string" && normalizeStatusName(entry.name);
    if (name) names.add(name);
    const category = normalizeStatusCategory(entry.statusCategory);
    if (category) categories.add(category);
  }
  for (const entry of rows.get(String(id)) ?? []) collect(entry);
  // Inline observations may contradict, but cannot supply, catalog evidence
  // for a trusted same-category pair.
  const catalog = { name: [...names][0], statusCategory: [...categories][0] };
  for (const entry of inline) collect(entry);
  if (names.size > 1)
    throw new JiraProtocolError(`conflicting status names for status ${id}`);
  if (categories.size > 1)
    throw new JiraProtocolError(destination && categories.has("done")
      ? `refusing transition to non-target terminal status ${id}`
      : `conflicting status categories for status ${id}`);
  return catalog;
}

function checkedRouteStatuses(rows, target, current, usable) {
  const inline = new Map([[String(current.id), [current]], [String(target), []]]);
  for (const item of usable) {
    const id = String(item.targetStatus);
    if (!inline.has(id)) inline.set(id, []);
    inline.get(id).push(
      { name: item.targetStatusName, statusCategory: item.targetStatusCategory },
      { statusCategory: item.statusCategory }
    );
  }
  const statuses = new Map();
  for (const [id, evidence] of inline) {
    const destination = id !== String(current.id) && id !== String(target);
    statuses.set(id, checkedStatus(rows, id, evidence, destination));
  }
  return statuses;
}

export async function fetchStatusById(watched) {
  const { payload } = await watched.request({
    path: "/rest/api/2/status",
  });
  if (!Array.isArray(payload))
    throw new JiraProtocolError("status catalog returned an unsupported body");
  return buildStatusById(payload);
}

// Category alone cannot order two workflow stages. Only automate known
// forward pairs, with consistent live and catalog status names.
const nextStages = new Map([
  ["intake", ["to do"]],
  ["assigned", ["in progress"]],
  ["in progress", ["review", "code review", "internal review", "testing"]],
  ["development", ["review", "code review", "internal review", "testing"]],
  ["review", ["testing"]],
  ["code review", ["testing"]],
  ["internal review", ["testing"]],
  ["testing", ["ready to release"]],
]);

function hasForwardEvidence(current, currentCategory, item, catalog) {
  const source = catalog.get(String(current.id));
  const destination = catalog.get(String(item.targetStatus));
  const category = normalizeStatusCategory(
    item.targetStatusCategory ?? item.statusCategory ?? destination?.statusCategory
  );
  if (!currentCategory || !category ||
      (source?.statusCategory && source.statusCategory !== currentCategory) ||
      (destination?.statusCategory && destination.statusCategory !== category))
    return false;
  if (currentCategory !== category)
    return isConfirmedForwardMovement(currentCategory, category);

  const from = normalizeStatusName(source?.name);
  const to = normalizeStatusName(destination?.name);
  const inlineName = normalizeStatusName(item.targetStatusName);
  return nextStages.get(from)?.includes(to) &&
    (!current.name || normalizeStatusName(current.name) === from) &&
    (!inlineName || inlineName === to);
}

export async function uniqueIndirectCandidate(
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

  const rows = (catalog.byId ??= await fetchStatusById(watched));
  const statusById = checkedRouteStatuses(rows, target, current, usable);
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
    currentStatusName: statusById.get(String(current.id))?.name,
    forward: catalog.forward,
    statusById,
  });
  const candidate = filtered.length === 1 ? filtered[0] : null;
  if (candidate && [
    candidate.targetStatusCategory,
    candidate.statusCategory,
    statusById.get(String(candidate.targetStatus))?.statusCategory,
  ].some((value) => normalizeStatusCategory(value) === "done"))
    throw new JiraProtocolError(
      `refusing transition to non-target terminal status ${candidate.targetStatus}`
    );
  if (candidate && catalog.forward &&
      !hasForwardEvidence(current, currentStatusCategory, candidate, statusById))
    throw new JiraProtocolError(
      `refusing indirect transition to status ${candidate.targetStatus} without forward evidence`
    );
  if (sole && !filtered.length)
    throw new JiraProtocolError(
      `refusing indirect transition to status ${sole.targetStatus} on route to ${target}`
    );
  return candidate;
}

export function pruneBackwardTransitions(
  usable,
  { target, visited, currentStatusCategory, currentStatusName, targetStatusCategory, statusById, forward }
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
    if (itemCategory === null) {
      return [];
    }
    kept.push(item);
  }
  // Count transitions, including distinct actions to the same status, before
  // consulting labels. A label may veto a sole choice but cannot select one.
  if (kept.length === 1 && String(kept[0].targetStatus) !== targetStr) {
    const [item] = kept;
    const catalogEntry = statusById?.get(String(item.targetStatus));
    const transitionName = normalizeStatusName(item.name);
    const names = [transitionName, normalizeStatusName(item.targetStatusName),
      normalizeStatusName(catalogEntry?.name)];
    if (
      names.some((name) => BACKWARD_OR_TRASH_PATTERN.test(name) || RETURN_ACTION.test(name)) ||
      (normalizedCurrentCategory === "indeterminate" &&
        normalizeStatusName(currentStatusName) !== "assigned" &&
        names.includes("in progress"))
    ) {
      return [];
    }
    if (
      normalizedTargetCategory !== "done" &&
      names.some((name) =>
        /\b(?:close|closed|done|resolve|resolved|complete|completed)\b/i.test(name)
      )
    ) {
      return [];
    }
  }
  return kept;
}
