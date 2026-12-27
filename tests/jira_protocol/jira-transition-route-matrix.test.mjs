import assert from "node:assert/strict";
import test from "node:test";
import { pruneBackwardTransitions } from "../../scripts/jira_protocol/route-pruning.mjs";

const active = "indeterminate";
const safe = {
  name: "Internal Review",
  targetStatus: "20",
  targetStatusName: "Peer Review",
  targetStatusCategory: active,
};
const neutral = {
  name: "Continue",
  targetStatus: "30",
  targetStatusName: "Engineering",
  targetStatusCategory: active,
};
const reset = { ...neutral, targetStatus: "40", name: "Reset", targetStatusCategory: "new" };

function prune(edges, options) {
  return pruneBackwardTransitions(edges, {
    target: "99",
    visited: new Set(["10218"]),
    currentStatusCategory: active,
    ...options,
  });
}

function expectExcluded(edge, options, heuristic = false) {
  assert.deepEqual(prune([edge], options), []);
  for (const pair of [[edge, safe], [safe, edge]]) {
    assert.deepEqual(prune(pair, options), heuristic ? pair : [safe]);
  }
  for (const pair of [[edge, reset], [reset, edge]]) {
    assert.deepEqual(prune(pair, options), []);
  }
}

for (const [target, targetStatusCategory] of [["Review", active], ["Done", "done"]]) {
  const confirmed = { targetStatusCategory, forward: true };

  for (const label of [
    "Back to develop", "Ready to develop", "Reopen", "Rejected",
    "  BaCk   to   DeVeLoPmEnT  ", "Return to development",
    "Back to In Progress", "Send back to development", "Reset to To Do",
    "Reset", "In Progress",
  ]) {
    test(`${target} vetoes ${label} independently on action, destination and catalog`, () => {
      expectExcluded({ ...neutral, name: label }, confirmed, true);
      expectExcluded({ ...neutral, targetStatusName: label }, confirmed, true);
      const catalog = {
        ...confirmed,
        statusById: new Map([["30", { name: label, statusCategory: active }]]),
      };
      expectExcluded(neutral, catalog, true);
      expectExcluded({ ...neutral, targetStatusName: undefined }, catalog, true);
    });
  }

  test(`${target} keeps legitimate progress and preserves multiple survivors`, () => {
    const start = { ...neutral, name: "Start", targetStatusName: "In Progress" };
    const next = { ...neutral, targetStatusCategory: "new" };
    const fromNew = { currentStatusCategory: "new", targetStatusCategory };
    assert.deepEqual(prune([start, next], fromNew), [start, next]);
    assert.deepEqual(prune([reset, start], fromNew), [reset, start]);
    const develop = { ...neutral, name: "Develop feature", targetStatusName: "Development Review" };
    assert.deepEqual(prune([safe, develop], confirmed), [safe, develop]);
    expectExcluded(next, confirmed);
    expectExcluded({ ...neutral, targetStatusCategory: "done" }, confirmed);
  });

  test(`${target} distinguishes missing, invalid and already excluded categories`, () => {
    const missing = { ...neutral, targetStatusCategory: undefined };
    const catalog = {
      ...confirmed,
      statusById: new Map([["30", { name: "Engineering", statusCategory: active }]]),
    };
    assert.deepEqual(prune([missing], catalog), [missing]);
    for (const [edge, options] of [
      [missing, confirmed],
      [{ ...neutral, targetStatusCategory: "invalid" }, catalog],
    ]) {
      assert.deepEqual(prune([edge], options), []);
      assert.deepEqual(prune([safe, edge], options), []);
      assert.deepEqual(prune([edge, safe], options), []);
      assert.deepEqual(prune([{ ...edge, name: "Back to development" }, safe], options), []);
    }
  });

  test(`${target} retains forward intent through unknown current category`, () => {
    const options = { ...confirmed, currentStatusCategory: undefined };
    const next = { ...neutral, targetStatusCategory: "new" };
    assert.deepEqual(prune([reset, next], options), [reset, next]);
    assert.deepEqual(prune([{ ...neutral, name: "Return to development" }], options), []);
  });
}

test("only known forward category changes initiate pruning without cached intent", () => {
  const rollback = { ...neutral, name: "Back to development" };
  for (const [currentStatusCategory, targetStatusCategory, confirmed] of [
    ["new", active, true], ["new", "done", true], [active, "done", true],
    [active, active, false], ["done", "done", false], ["done", active, false],
    [undefined, active, false], [undefined, "done", false], [active, undefined, false],
  ]) {
    const options = { currentStatusCategory, targetStatusCategory };
    assert.deepEqual(prune([rollback], options), confirmed ? [] : [rollback]);
    assert.deepEqual(prune([rollback, safe], options), [rollback, safe]);
  }
});

test("pruning preserves direct targets including duplicates regardless of rollback labels", () => {
  const direct = { ...reset, targetStatus: "99", targetStatusCategory: "done" };
  const duplicate = { ...direct, name: "Reopen" };
  const options = { forward: true, targetStatusCategory: active };
  assert.deepEqual(prune([reset, direct], options), [direct]);
  assert.deepEqual(prune([direct, duplicate], options), [direct, duplicate]);
});
