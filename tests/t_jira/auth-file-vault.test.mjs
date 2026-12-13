import test from "node:test";
import assert from "node:assert/strict";
import {
  checkProfileInput,
  clearBoth,
  decodeEnrollment,
  localPreflight,
  durableEpoch,
} from "../../scripts/t-jira-auth-local.mjs";

test("malformed enrollment bytes fail as config during preflight", () => {
  assert.throws(
    () => localPreflight(() => decodeEnrollment(Buffer.from([255]))),
    { code: "JIRA_AUTH_CONFIG" }
  );
  assert.equal(decodeEnrollment(Buffer.from("fixture\r\n")), "fixture");
});

test("profile inputs cannot overlap managed files", () => {
  for (const name of [
    "SESSION.aesgcm",
    "session.aesgcm.",
    "SESSION.txt",
    "session.txt.",
    "session-valid-" + "a".repeat(64),
    "login.lock",
    "otp-state.json",
  ])
    assert.throws(() => checkProfileInput(name), { code: "JIRA_AUTH_CONFIG" });
  checkProfileInput("otp.uri");
});

test("upgrade close clears legacy state even on file failure and propagates errors", async () => {
  const calls = [];
  const legacy = { clear: () => calls.push("legacy") };
  await clearBoth(() => calls.push("file"), legacy);
  await assert.rejects(
    clearBoth(() => Promise.reject(Error("file")), legacy),
    /file/
  );
  await assert.rejects(
    clearBoth(() => calls.push("file"), {
      clear: () => Promise.reject(Error("broker")),
    }),
    /broker/
  );
  assert.deepEqual(calls, ["file", "legacy", "legacy", "file"]);
});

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
