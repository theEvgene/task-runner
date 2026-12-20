import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import {
  EXPIRES,
  assertNoStateWrites,
  authError,
  authSuccess,
  bridgeFixture,
  fixture,
  readSuccess,
  responseFor,
  routesFor,
} from "./fixtures/diagnostics-cli-harness.mjs";

test("help, registry, and offline validation expose the diagnostic commands", (t) => {
  const f = fixture(t);
  const help = f.call(["--help", "--json"]);
  assert.equal(help.code, 0);
  for (const name of ["doctor", "readiness", "recover-session"])
    assert.ok(help.body.commands[name]);
  assert.ok(
    help.body.workflows.some((w) => w.name === "managed-session-diagnostics")
  );
  assert.deepEqual(
    help.body.commands["recover-session"].required_options,
    ["plan"]
  );

  const cmdHelp = f.call(["doctor", "--help", "--json"]);
  assert.equal(cmdHelp.code, 0);
  assert.deepEqual(Object.keys(cmdHelp.body.commands), ["doctor"]);

  const validated = f.call([
    "validate",
    "--target-command",
    "recover-session",
    "--plan",
    "--issue",
    "LEL-2",
    "--op-id",
    "OP-216",
  ]);
  assert.equal(validated.code, 0);
  assert.equal(validated.body.ok, true);
  assert.equal(validated.body.normalized.plan, true);
  assert.equal(validated.body.normalized.opId, "OP-216");

  rmSync(f.env.T_JIRA_LOG_FILE, { force: true });
  const missingPlan = f.call(["recover-session", "--issue", "LEL-2"]);
  assert.equal(missingPlan.code, 2);
  assert.equal(missingPlan.body.error.code, "INVALID_REQUEST");
  assert.equal(existsSync(f.env.T_JIRA_LOG_FILE), false);

  const malformedRecover = f.call([
    "recover-session",
    "--plan",
    "--unknown-option",
  ]);
  assert.equal(malformedRecover.code, 2);
  assert.equal(existsSync(f.env.T_JIRA_LOG_FILE), false);

  const badIssue = f.call(["doctor", "--issue", "bad key"]);
  assert.equal(badIssue.code, 2);
  assert.equal(badIssue.body.error.code, "INVALID_REQUEST");
});

test("AC1: Dell doctor uses the configured managed route and returns one safe Lenovo operator action on JIRA_AUTH_REQUIRED", (t) => {
  const f = bridgeFixture(t);
  const authRequired = authError({
    code: "JIRA_AUTH_REQUIRED",
    message: "Managed Jira login required",
  });
  const result = f.call(["doctor", "--mode", "bridge", "--issue", "LEL-42"], {
    routes: routesFor({ auth: authRequired }),
  });
  assert.equal(result.code, 1);
  assert.equal(result.body.schema, "t-jira-diagnostic/1");
  assert.equal(result.body.command, "doctor");
  assert.equal(result.body.mode, "bridge");
  assert.equal(result.body.route, "bridge");
  assert.equal(result.body.classification, "AUTH_EXPIRED");
  assert.equal(result.body.error.code, "AUTH_EXPIRED");
  assert.deepEqual(
    result.body.probes.map((p) => [p.step, p.ok, p.classification]),
    [
      ["binding", true, "OK"],
      ["auth_check", false, "AUTH_EXPIRED"],
    ]
  );
  assert.equal(result.requests.length, 1);
  assert.equal(result.requests[0].action, "run");
  assert.equal(result.requests[0].cwd, "C:\\lenovo\\skills\\t-jira");
  assert.deepEqual(result.requests[0].logical.slice(-3), [
    "auth-check",
    "--mode",
    "lenovo-local",
  ]);
  assert.equal(
    result.requests.some((request) =>
      request.logical.includes("auth-login")
    ),
    false
  );

  assert.deepEqual(result.body.operator_login, {
    required: true,
    prompts: 1,
    shared_single_prompt: true,
    terminal: "lenovo",
    interactive: true,
    two_factor_terminal: "lenovo",
    login_data_via_queue: false,
  });
  const loginActions = result.body.next_actions.filter(
    (action) => action.kind === "operator" && action.action === "login"
  );
  assert.equal(loginActions.length, 1);
  assert.deepEqual(loginActions[0].argv, [
    "auth-login",
    "--mode",
    "lenovo-local",
  ]);
  assert.equal(loginActions[0].where, "lenovo");
  assert.equal(loginActions[0].terminal, "lenovo");
  assert.equal(loginActions[0].two_factor_terminal, "lenovo");
  assert.equal(loginActions[0].shared_single_prompt, true);
  assert.equal(loginActions[0].login_data_via_queue, false);
  assert.match(loginActions[0].reason, /Lenovo terminal/);

  const authCheck = result.body.next_actions.find(
    (action) => action.kind === "auth_check"
  );
  assert.deepEqual(authCheck.argv, ["auth-check", "--mode", "bridge"]);
  const repeatRead = result.body.next_actions.find(
    (action) => action.kind === "read"
  );
  assert.deepEqual(repeatRead.argv, [
    "read-fields",
    "--issue",
    "LEL-42",
    "--fields",
    "summary,status",
    "--mode",
    "bridge",
  ]);
  assert.equal(existsSync(f.stages.bridgeStateDir), false);
  assert.equal(existsSync(f.stages.stateDir), false);
});

test("AC5: fixtures distinguish all six canonical managed-session failures", (t) => {
  const f = bridgeFixture(t);
  const cases = [
    {
      expected: "NETWORK_UNAVAILABLE",
      error: {
        code: "JIRA_AUTH_REQUIRED",
        message: "Jira account/session verification failed",
        stage: "proof",
        reason: "request",
      },
      kind: "operator",
      action: "check_route",
    },
    {
      expected: "BROKER_NOT_RUNNING",
      error: {
        code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
        message: "Local memory broker unavailable",
      },
      kind: "local_operator_step",
      action: "recover_standby",
    },
    {
      expected: "WORKER_EPOCH_CHANGED",
      error: {
        code: "JIRA_AUTH_WORKER_CHANGED",
        message: "Worker changed during login",
      },
      kind: "local_operator_step",
      action: "recover_standby",
    },
    {
      expected: "AUTH_EXPIRED",
      error: {
        code: "JIRA_AUTH_REQUIRED",
        message: "Managed Jira login required",
      },
      kind: "operator",
      action: "login",
    },
    {
      expected: "AUTH_BUSY",
      error: {
        code: "JIRA_AUTH_BUSY",
        message: "Local authentication operation is locked; inspect before retrying",
      },
      kind: "wait",
      action: "let_current_operation_finish",
    },
    {
      expected: "AUTH_INTERACTION_REQUIRED",
      error: {
        code: "JIRA_AUTH_LOGIN_FAILED",
        message: "Local login did not complete",
        stage: "otp-request",
        reason: "otp",
      },
      kind: "operator",
      action: "login",
    },
  ];
  for (const item of cases) {
    const result = f.call(["doctor", "--mode", "bridge", "--issue", "LEL-7"], {
      routes: routesFor({ auth: authError(item.error) }),
      stubLog: join(f.dir, `stub-${item.expected}.jsonl`),
    });
    assert.equal(result.code, 1, item.expected);
    assert.equal(result.body.ok, false, item.expected);
    assert.equal(result.body.classification, item.expected);
    assert.equal(result.body.error.code, item.expected);
    assert.equal(
      result.body.probes[1].classification,
      item.expected,
      item.expected
    );
    assert.equal(result.body.next_actions[0].kind, item.kind, item.expected);
    assert.equal(result.body.next_actions[0].action, item.action, item.expected);
    assert.equal(
      result.requests.some((request) =>
        request.logical.some((arg) =>
          /^(confirm|resume|comment|edit|assign|flag|transition|transition-to-status|create-subtask|create-backlog-issue)$/.test(
            arg
          )
        )
      ),
      false,
      item.expected
    );
    if (
      item.expected === "AUTH_EXPIRED" ||
      item.expected === "AUTH_INTERACTION_REQUIRED"
    ) {
      assert.equal(result.body.operator_login.prompts, 1);
      assert.equal(result.body.operator_login.shared_single_prompt, true);
      assert.equal(
        result.body.next_actions.filter(
          (action) => action.kind === "operator" && action.action === "login"
        ).length,
        1
      );
    }
    if (item.kind === "local_operator_step") {
      assert.equal(result.body.next_actions[0].where, "lenovo");
      assert.equal(result.body.next_actions[0].blocked, true);
      assert.equal(
        result.body.next_actions[0].blocker,
        "NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM"
      );
      assert.deepEqual(result.body.next_actions[0].forbidden_origins, [
        "dell",
        "queue",
        "worker_job",
        "scheduler",
      ]);
    }
    if (item.expected === "AUTH_BUSY") {
      assert.equal(result.body.next_actions[0].parallel_login, false);
    }
  }
});

test("AC5/AC7: readiness reports definition-only Ready without a process and never claims serving", (t) => {
  const f = bridgeFixture(t);
  const standbyPath = join(f.dir, "standby.json");
  writeFileSync(
    standbyPath,
    JSON.stringify({
      definition_ready: true,
      process_present: false,
      authorized_mechanism: false,
    })
  );
  const readiness = f.call(
    ["readiness", "--mode", "bridge", "--issue", "LEL-5"],
    {
      routes: routesFor({
        auth: authSuccess(),
        read: readSuccess("LEL-5"),
      }),
      env: { T_JIRA_STANDBY_PROBE_FILE: standbyPath },
    }
  );
  assert.equal(readiness.code, 1);
  assert.equal(readiness.body.command, "readiness");
  assert.equal(readiness.body.ok, false);
  assert.equal(readiness.body.ready, false);
  assert.equal(readiness.body.status, "definition_only");
  assert.equal(readiness.body.classification, "BROKER_NOT_RUNNING");
  assert.equal(readiness.body.standby.definition_ready, true);
  assert.equal(readiness.body.standby.process_present, false);
  assert.equal(readiness.body.standby.definition_only, true);
  assert.equal(readiness.body.standby.serving, "unverified");
  assert.equal(readiness.body.standby.proof_of_serving, false);
  assert.equal(readiness.body.standby.authorized_mechanism, false);
  assert.deepEqual(
    readiness.body.probes.map((p) => [p.step, p.ok]),
    [
      ["binding", true],
      ["auth_check", true],
      ["safe_read", true],
    ]
  );
  assert.equal(readiness.body.next_actions[0].kind, "local_operator_step");
  assert.equal(readiness.body.next_actions[0].blocked, true);
  assert.equal(
    readiness.body.next_actions[0].blocker,
    "NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM"
  );
  assert.equal(readiness.body.next_actions[0].where, "lenovo");
  assert.equal(JSON.stringify(readiness.body).includes("Start-ScheduledTask"), false);
});

test("AC5: recover-session --plan changes no state and keeps login/read/status/resume actions safe", (t) => {
  const f = bridgeFixture(t);
  const authRequired = authError({
    code: "JIRA_AUTH_REQUIRED",
    message: "Managed Jira login required",
  });
  const plan = f.call(
    [
      "recover-session",
      "--plan",
      "--mode",
      "bridge",
      "--issue",
      "LEL-42",
      "--op-id",
      "OP-216",
    ],
    { routes: routesFor({ auth: authRequired }) }
  );
  assert.equal(plan.code, 0);
  assert.equal(plan.body.schema, "t-jira-recover-plan/1");
  assert.equal(plan.body.plan_only, true);
  assert.equal(plan.body.state_changed, false);
  assert.equal(plan.body.recovery_executed, false);
  assert.equal(plan.body.classification, "AUTH_EXPIRED");
  assert.equal(plan.body.operator_login.prompts, 1);
  assert.deepEqual(
    plan.body.steps.map((step) => [step.order, step.kind, step.action ?? null]),
    [
      [1, "operator", "login"],
      [2, "auth_check", null],
      [3, "read", null],
      [4, "status", null],
      [5, "resume", null],
    ]
  );
  const status = plan.body.steps.find((step) => step.kind === "status");
  const resume = plan.body.steps.find((step) => step.kind === "resume");
  assert.deepEqual(status.argv, ["status", "--op-id", "OP-216"]);
  assert.deepEqual(resume.argv, ["resume", "--op-id", "OP-216"]);
  assert.equal(
    plan.body.steps.some((step) => /confirm/i.test(JSON.stringify(step))),
    false
  );
  assert.equal(
    JSON.stringify(plan.body).toLowerCase().includes("confirm"),
    false
  );
  assert.equal(plan.requests.length, 1);
  assert.equal(plan.requests[0].action, "run");
  assert.deepEqual(plan.requests[0].logical.slice(-3), [
    "auth-check",
    "--mode",
    "lenovo-local",
  ]);
  assertNoStateWrites(f);

  const healthyPlan = f.call(
    [
      "recover-session",
      "--plan",
      "--mode",
      "bridge",
      "--issue",
      "LEL-42",
      "--op-id",
      "OP-216",
    ],
    {
      routes: routesFor({
        auth: authSuccess(),
        read: readSuccess("LEL-42"),
      }),
      stubLog: join(f.dir, "stub-healthy-plan.jsonl"),
    }
  );
  assert.equal(healthyPlan.code, 0);
  assert.equal(healthyPlan.body.classification, "OK");
  assert.deepEqual(
    healthyPlan.body.steps.map((step) => step.kind),
    ["status", "resume"]
  );
  assert.deepEqual(healthyPlan.body.steps[0].argv, [
    "status",
    "--op-id",
    "OP-216",
  ]);
  assert.deepEqual(healthyPlan.body.steps[1].argv, [
    "resume",
    "--op-id",
    "OP-216",
  ]);
  assert.equal(
    healthyPlan.requests.some((request) =>
      request.logical.some((arg) => /confirm|write/.test(arg))
    ),
    false
  );
  assertNoStateWrites(f);
});

test("AC2/AC7: after login doctor verifies the session and repeats the interrupted safe read in order", (t) => {
  const f = bridgeFixture(t);
  const result = f.call(
    ["doctor", "--mode", "bridge", "--issue", "LEL-42"],
    {
      routes: routesFor({
        auth: authSuccess(),
        read: readSuccess("LEL-42"),
      }),
    }
  );
  assert.equal(result.code, 0);
  assert.equal(result.body.ok, true);
  assert.equal(result.body.classification, "OK");
  assert.deepEqual(
    result.body.probes.map((p) => [p.step, p.ok, p.classification]),
    [
      ["binding", true, "OK"],
      ["auth_check", true, "AUTHENTICATED"],
      ["safe_read", true, "READ_OK"],
    ]
  );
  assert.equal(result.body.probes[1].verified, true);
  assert.equal(result.body.probes[1].expiresAt, EXPIRES);
  assert.equal(result.body.probes[2].issue, "LEL-42");
  assert.equal(result.body.probes[2].comprehensive, true);
  assert.deepEqual(result.body.next_actions, []);
  assert.deepEqual(
    result.requests.map((request) => request.logical[1]),
    ["auth-check", "read-fields"]
  );
  assert.ok(
    result.requests[1].logical.includes("LEL-42") &&
      result.requests[1].logical.includes("summary,status")
  );
  assert.equal(existsSync(f.stages.bridgeStateDir), false);
  assert.equal(existsSync(f.stages.stateDir), false);
});

test("AC6: recovery plan stays local-only, blocks without a pre-authorized mechanism, and never starts or alters anything", (t) => {
  const f = bridgeFixture(t);
  const brokerDown = authError({
    code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
    message: "Local memory broker unavailable",
  });
  const blocked = f.call(
    [
      "recover-session",
      "--plan",
      "--mode",
      "bridge",
      "--issue",
      "LEL-3",
    ],
    {
      routes: routesFor({ auth: brokerDown }),
      stubLog: join(f.dir, "stub-blocked.jsonl"),
    }
  );
  assert.equal(blocked.code, 0);
  assert.equal(blocked.body.classification, "BROKER_NOT_RUNNING");
  assert.deepEqual(blocked.body.blockers, [
    "NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM",
  ]);
  const localStep = blocked.body.steps[0];
  assert.equal(localStep.kind, "local_operator_step");
  assert.equal(localStep.action, "recover_standby");
  assert.equal(localStep.where, "lenovo");
  assert.equal(localStep.interactive, true);
  assert.equal(localStep.blocked, true);
  assert.equal(localStep.authorized_mechanism, "none");
  assert.equal(localStep.blocker, "NO_AUTHORIZED_LOCAL_RECOVERY_MECHANISM");
  assert.deepEqual(localStep.forbidden_origins, [
    "dell",
    "queue",
    "worker_job",
    "scheduler",
  ]);
  for (const forbidden of [
    "start_standby_from_dell",
    "start_standby_from_queue",
    "start_standby_in_worker_job",
    "start_standby_via_scheduler",
    "create_second_broker",
    "modify_auth_profile",
    "send_login_data_via_queue",
    "resubmit_original_job",
    "replay_uncertain_write",
  ])
    assert.ok(blocked.body.forbidden_actions.includes(forbidden));
  assert.equal(
    /Start-ScheduledTask|Register-ScheduledTask|schtasks/i.test(
      JSON.stringify(blocked.body)
    ),
    false
  );
  assert.equal(
    blocked.requests.some((request) =>
      request.logical.some((arg) => /auth-login|confirm/.test(arg))
    ),
    false
  );
  assertNoStateWrites(f);

  const standbyPath = join(f.dir, "standby.json");
  writeFileSync(
    standbyPath,
    JSON.stringify({
      definition_ready: true,
      process_present: false,
      authorized_mechanism: true,
    })
  );
  const authorized = f.call(
    [
      "recover-session",
      "--plan",
      "--mode",
      "bridge",
      "--issue",
      "LEL-3",
    ],
    {
      routes: routesFor({ auth: brokerDown }),
      env: { T_JIRA_STANDBY_PROBE_FILE: standbyPath },
      stubLog: join(f.dir, "stub-authorized.jsonl"),
    }
  );
  assert.equal(authorized.code, 0);
  assert.equal(authorized.body.recovery_executed, false);
  assert.equal(authorized.body.state_changed, false);
  assert.deepEqual(authorized.body.blockers, []);
  assert.equal(authorized.body.steps[0].blocked, false);
  assert.equal(authorized.body.steps[0].authorized_mechanism, "available");
  assert.equal(authorized.body.steps[0].where, "lenovo");
  assert.equal(authorized.body.standby.definition_only, true);
  assert.equal(authorized.body.standby.proof_of_serving, false);
  assert.equal(
    authorized.requests.some((request) =>
      request.logical.some((arg) => /auth-login|confirm/.test(arg))
    ),
    false
  );
  assertNoStateWrites(f);
});
