import test from "node:test";
import assert from "node:assert/strict";
import { durableEpoch } from "../../scripts/t-jira-auth-local.mjs";

const profile = {
  binding: "a".repeat(64),
};

test("the saved epoch is stable across a worker restart while validation still runs", () => {
  let validations = 0;
  let pid = 100;
  const validate = () => {
    validations += 1;
    pid += 1; // every call simulates a restarted worker identity
    return `worker-${pid}`;
  };
  const first = durableEpoch(profile, validate);
  const second = durableEpoch(profile, validate);
  assert.equal(first, second);
  assert.equal(validations, 2);
  assert.match(first, /^[0-9a-f]{64}$/);
});

test("a changed profile binding changes the saved epoch and a failed validation refuses", () => {
  const other = { ...profile, binding: "b".repeat(64) };
  assert.notEqual(
    durableEpoch(profile, () => "worker"),
    durableEpoch(other, () => "worker")
  );
  assert.throws(() =>
    durableEpoch(profile, () => {
      throw new Error("worker invalid");
    })
  );
  assert.throws(() =>
    durableEpoch({ binding: "not-a-digest" }, () => "worker")
  );
});
