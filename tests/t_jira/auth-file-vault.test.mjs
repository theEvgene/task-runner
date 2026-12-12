import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  durableEpoch,
  durableVaultStatus,
  selectSessionVault,
} from "../../scripts/t-jira-auth-local.mjs";

// Synthetic profile/state fixtures only: no Windows profile, ACL, broker or
// network resource is touched by this suite.
const profile = {
  binding: "a".repeat(64),
  root: join(tmpdir(), "auth-file-vault-fixture"),
  key: randomBytes(32),
  c: { brokerPort: 1 },
};
const state = { schema: "t-jira-otp-state/1" };

function fixtureVault(log) {
  return (receivedProfile, receivedState) => {
    log.push({ receivedProfile, receivedState });
    return {
      load: () => null,
      save: async () => {},
      clear: async () => {},
      invalidate: () => {},
      exclusive: (work) => work(),
      close: async () => {},
    };
  };
}

test("the durable file vault is the default store and receives profile and OTP state", () => {
  const log = [];
  const store = selectSessionVault(profile, state, fixtureVault(log));
  assert.equal(log.length, 1);
  assert.equal(log[0].receivedProfile, profile);
  assert.equal(log[0].receivedState, state);
  assert.equal(typeof store.close, "function");
});

test("the legacy broker vault is used only when the durable module is absent", () => {
  const store = selectSessionVault(profile, null, null);
  for (const name of ["load", "save", "clear", "exclusive"]) {
    assert.equal(typeof store[name], "function", name);
  }
  assert.equal(store.close, undefined);
});

test("a store that does not satisfy the vault contract refuses", () => {
  assert.throws(() =>
    selectSessionVault(profile, state, () => ({ load() {} }))
  );
});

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

test("the durable sibling module gap is reported, not silently assumed", (t) => {
  const status = durableVaultStatus();
  assert.equal(status.specifier, "./t-jira-auth-file.mjs");
  if (status.available) {
    assert.equal(status.status, "ready");
    return;
  }
  t.diagnostic(
    `durable file vault ${status.specifier} is absent; the legacy broker fallback is active`
  );
  assert.equal(status.status, "absent");
});
