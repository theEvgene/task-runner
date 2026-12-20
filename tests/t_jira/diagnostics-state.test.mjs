import test from "node:test";
import assert from "node:assert/strict";
import {
  classifyDiagnostic,
  nextActionsFor,
} from "../../scripts/t-jira-diagnostics.mjs";
import { probeFromError } from "../../scripts/t-jira-probes-results.mjs";

test("probe error.state selects worker epoch recovery instead of login", () => {
  const probe = probeFromError("auth_check", "auth-check", {
    code: "JIRA_AUTH_REQUIRED",
    message: "Managed Jira login required",
    state: "WORKER_EPOCH_CHANGED",
  });
  assert.equal(probe.ok, false);
  assert.equal(probe.classification, "WORKER_EPOCH_CHANGED");
  assert.match(probe.message, /binding/i);
  const actions = nextActionsFor(probe.classification, {
    mode: "bridge",
    issueKey: "LEL-1",
  });
  assert.equal(actions[0].kind, "local_operator_step");
  assert.ok(actions.some((action) => action.kind === "auth_check"));
  assert.equal(
    actions.some((action) => action.action === "login"),
    false
  );
});

test("probe error.state AUTH_BUSY selects wait instead of login", () => {
  const probe = probeFromError("auth_check", "auth-check", {
    code: "JIRA_AUTH_REQUIRED",
    message: "Managed Jira login required",
    state: "AUTH_BUSY",
  });
  assert.equal(probe.ok, false);
  assert.equal(probe.classification, "AUTH_BUSY");
  const actions = nextActionsFor(probe.classification, {
    mode: "bridge",
    issueKey: "LEL-1",
  });
  assert.equal(actions[0].kind, "wait");
  assert.equal(actions[0].action, "let_current_operation_finish");
  assert.equal(
    actions.some((action) => action.action === "login"),
    false
  );
});

test("bare JIRA_AUTH_LOCAL_UNAVAILABLE maps to LOCAL_UNAVAILABLE with local guidance", () => {
  const diagnostic = classifyDiagnostic({
    code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
  });
  assert.equal(diagnostic.code, "LOCAL_UNAVAILABLE");
  assert.match(diagnostic.message, /local/i);
  assert.match(diagnostic.message, /profile|identity|directory/i);
  const actions = nextActionsFor(diagnostic.code, {
    mode: "lenovo-local",
    issueKey: "LEL-1",
  });
  assert.ok(actions.some((action) => action.where === "lenovo"));
  assert.equal(
    actions.some((action) => action.action === "login"),
    false
  );
});
