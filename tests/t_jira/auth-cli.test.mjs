import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  mkdtempSync,
  rmSync,
  existsSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";

const CLI = fileURLToPath(new URL("../../scripts/t-jira.mjs", import.meta.url));
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), "jira-auth-cli-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const log = join(dir, "log.jsonl");
  const env = {
    ...process.env,
    LOCALAPPDATA: dir,
    T_JIRA_HTTP_AUTH: "managed",
    T_JIRA_AUTH_CONFIG: join(dir, "missing.json"),
    T_JIRA_LOCAL: "0",
    JIRA_PROTOCOL_TEST_MODE: "0",
    T_JIRA_LOG_FILE: log,
    T_JIRA_STATE_DIR: join(dir, "state"),
    T_JIRA_LEGACY_SESSION_COOKIE: "JSESSIONID=synthetic-secret",
  };
  const call = (args, extra = {}) => {
    const p = spawnSync(process.execPath, [CLI, ...args], {
      env: { ...env, ...extra },
      encoding: "utf8",
      timeout: 30000,
    });
    assert.equal(p.error, undefined);
    assert.ok(!(p.stdout + p.stderr).includes("synthetic-secret"));
    return {
      code: p.status,
      body: JSON.parse(p.stdout),
      stdout: p.stdout,
      stderr: p.stderr,
    };
  };
  return { call, log, dir };
}
test("managed help is offline and does not touch the provider, state or log", (t) => {
  const f = fixture(t);
  const { code, body } = f.call(["--help", "--json"]);
  assert.equal(code, 0);
  for (const name of ["auth-login", "auth-check", "auth-close"])
    assert.ok(body.commands[name]);
  assert.ok(body.workflows.some((x) => x.name === "managed-http-login"));
  assert.equal(existsSync(f.log), false);
  assert.equal(existsSync(join(f.dir, "state")), false);
  assert.equal(f.call(["validate", "--target-command", "auth-login"]).code, 0);
});
test("Dell bridge refuses login/close before queue discovery; missing local profile fails closed", (t) => {
  const f = fixture(t);
  for (const command of ["auth-login", "auth-close"]) {
    const result = f.call([command, "--mode", "bridge"]);
    assert.notEqual(result.code, 0);
    assert.equal(result.body.error.code, "JIRA_AUTH_LOCAL_ONLY");
    assert.equal(result.body.next_actions[0].kind, "operator");
  }
  // The confirmation flag is scoped to auth-login only and never widens close.
  const close = f.call(["auth-close", "--confirm-legacy-pause"]);
  assert.equal(close.code, 2);
  assert.equal(close.body.error.code, "INVALID_REQUEST");
  const read = f.call([
    "read-fields",
    "--issue",
    "LEL-1",
    "--confirm-legacy-pause",
  ]);
  assert.equal(read.code, 2);
  assert.equal(read.body.error.code, "INVALID_REQUEST");
  const check = f.call(["auth-check", "--mode", "lenovo-local"]);
  assert.notEqual(check.code, 0);
  assert.equal(check.body.error.code, "JIRA_AUTH_CONFIG");
  assert.deepEqual(check.body.next_actions, [
    {
      kind: "operator",
      reason: check.body.hint,
    },
  ]);
  assert.match(check.body.hint, /managed-auth profile/);
  assert.ok(!readFileSync(f.log, "utf8").includes("synthetic-secret"));
  assert.equal(existsSync(join(f.dir, "state")), false);
});

test("malformed auth arguments never echo a synthetic code or enrollment URI", (t) => {
  const f = fixture(t);
  const synthetic = [
    "914257",
    "otpauth://totp/Fixture:test?secret=JBSWY3DPEHPK3PXP&issuer=Fixture",
  ];
  for (const [index, secret] of synthetic.entries()) {
    // An embedded value is a malformed option, not a value: only the option
    // name may appear, in both local and bridge argument paths.
    for (const mode of ["lenovo-local", "bridge"]) {
      const args = [
        "auth-login",
        "--mode",
        mode,
        `--confirm-legacy-pause=${secret}`,
      ];
      const result = f.call(args);
      assert.equal(result.code, 2);
      assert.equal(result.body.error.code, "INVALID_REQUEST");
      assert.equal(result.body.error.message, "Unknown option --<option>");
      for (const text of [result.stdout, result.stderr])
        assert.ok(!text.includes(secret), `mode ${mode} echoed argv ${index}`);
    }
    // A positional value and a missing option value are never echoed either.
    assert.equal(f.call(["auth-login", "--otp-" + secret]).code, 2);
    assert.equal(f.call(["auth-login", "--op-id", secret]).code, 2);
    const positional = f.call(["auth-login", secret]);
    assert.equal(positional.code, 2);
    assert.equal(positional.body.error.message, "Unexpected argument");
    const missing = f.call(["read-fields", "--issue", `--mode=${secret}`]);
    assert.equal(missing.code, 2);
    assert.equal(missing.body.error.message, "Missing value for --issue");
    assert.ok(!missing.stdout.includes(secret));
  }
  const log = readFileSync(f.log, "utf8");
  for (const secret of synthetic) assert.ok(!log.includes(secret));
  assert.ok(!log.includes("otpauth"));
  assert.equal(existsSync(join(f.dir, "state")), false);
});

test("managed login-required receipt survives the existing signed bridge route", (t) => {
  const f = fixture(t),
    config = join(f.dir, "bridge.json"),
    log = join(f.dir, "stub.jsonl");
  const stub = fileURLToPath(
    new URL("./fixtures/stub-bridge.mjs", import.meta.url)
  );
  writeFileSync(
    config,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: join(f.dir, "queue"),
      key_file: join(f.dir, "key.bin"),
      key_format: "raw",
      dell_python: process.execPath,
      lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
      jira_instance: "jira3.tcsbank.ru",
      wait_seconds: 1,
      poll_seconds: 0.1,
    })
  );
  const next_actions = [
    { kind: "operator", argv: ["auth-login", "--mode", "lenovo-local"] },
  ];
  const receipt = {
    ok: false,
    error: {
      code: "JIRA_AUTH_REQUIRED",
      message: "Managed Jira login required",
    },
    next_actions,
  };
  const response = {
    exit: 0,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: {
        id: "__JOB_ID__",
        status: "completed",
        exit_code: 1,
        stdout: JSON.stringify(receipt),
        stderr: "",
        timed_out: false,
        output_truncated: false,
      },
    },
  };
  const result = f.call(["auth-check", "--mode", "bridge"], {
    T_JIRA_BRIDGE_CONFIG: config,
    T_JIRA_BRIDGE_HELPER: stub,
    T_JIRA_BRIDGE_STATE_DIR: join(f.dir, "bridge-state"),
    STUB_LOG: log,
    STUB_RESPONSE: JSON.stringify(response),
  });
  assert.equal(result.code, 1);
  assert.equal(result.body.error.code, "JIRA_AUTH_REQUIRED");
  assert.deepEqual(result.body.next_actions, next_actions);
  const request = JSON.parse(readFileSync(log, "utf8").trim());
  assert.deepEqual(request.logical.slice(-3), [
    "auth-check",
    "--mode",
    "lenovo-local",
  ]);
  assert.ok(!JSON.stringify(request).includes("synthetic-secret"));
});

function bridgeRoute(t, response) {
  const f = fixture(t),
    config = join(f.dir, "bridge.json"),
    log = join(f.dir, "stub.jsonl");
  const stub = fileURLToPath(
    new URL("./fixtures/stub-bridge.mjs", import.meta.url)
  );
  writeFileSync(
    config,
    JSON.stringify({
      schema: "task-runner/lan-bridge-config/1",
      queue_dir: join(f.dir, "queue"),
      key_file: join(f.dir, "key.bin"),
      key_format: "raw",
      dell_python: process.execPath,
      lenovo_jira_working_dir: "C:\\lenovo\\skills\\t-jira",
      jira_instance: "jira3.tcsbank.ru",
      wait_seconds: 1,
      poll_seconds: 0.1,
    })
  );
  const call = (args) =>
    f.call(args, {
      T_JIRA_BRIDGE_CONFIG: config,
      T_JIRA_BRIDGE_HELPER: stub,
      T_JIRA_BRIDGE_STATE_DIR: join(f.dir, "bridge-state"),
      STUB_LOG: log,
      STUB_RESPONSE: JSON.stringify(response),
    });
  const request = () => JSON.parse(readFileSync(log, "utf8").trim());
  return { f, call, request };
}

test("confirmed legacy pause recovery forwards only the flag and returns the Lenovo receipt", (t) => {
  const receipt = {
    ok: true,
    outcome: "authenticated",
    verified: true,
    expiresAt: 1893456000000,
  };
  const response = {
    exit: 0,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: {
        id: "__JOB_ID__",
        status: "completed",
        exit_code: 0,
        stdout: JSON.stringify(receipt),
        stderr: "",
        timed_out: false,
        output_truncated: false,
      },
    },
  };
  const b = bridgeRoute(t, response);
  const result = b.call([
    "auth-login",
    "--mode",
    "bridge",
    "--confirm-legacy-pause",
  ]);
  assert.equal(result.code, 0);
  assert.deepEqual(result.body, {
    ...receipt,
    mode: "bridge",
    job_id: result.body.job_id,
  });
  const request = b.request();
  // Only the confirmation flag reaches Lenovo; no profile input or secret does.
  assert.deepEqual(request.logical.slice(-4), [
    "auth-login",
    "--confirm-legacy-pause",
    "--mode",
    "lenovo-local",
  ]);
  assert.deepEqual(request.env, {});
  assert.ok(!JSON.stringify(request).includes("synthetic-secret"));
  assert.equal(existsSync(join(b.f.dir, "state")), false);
});

test("a spent legacy pause surfaces the typed Lenovo refusal without a retry", (t) => {
  const refusal = {
    ok: false,
    error: {
      code: "JIRA_AUTH_PAUSED",
      message: "Legacy pause recovery is not eligible for this profile",
    },
    hint: "Run auth-login locally on Lenovo to verify the binding and enable automatic login again.",
    next_actions: [],
  };
  const response = {
    exit: 0,
    body: {
      ok: true,
      job_id: "__JOB_ID__",
      payload: {
        id: "__JOB_ID__",
        status: "completed",
        exit_code: 1,
        stdout: JSON.stringify(refusal),
        stderr: "",
        timed_out: false,
        output_truncated: false,
      },
    },
  };
  const b = bridgeRoute(t, response);
  const result = b.call([
    "auth-login",
    "--mode",
    "bridge",
    "--confirm-legacy-pause",
  ]);
  assert.equal(result.code, 1);
  assert.equal(result.body.error.code, "JIRA_AUTH_PAUSED");
  assert.match(result.body.error.message, /not eligible/);
  assert.deepEqual(result.body.next_actions, []);
  assert.equal(b.request().logical.filter((x) => x === "auth-login").length, 1);
});

test("confirmed bridge recovery fails closed without bridge settings", (t) => {
  const f = fixture(t);
  const result = f.call(
    ["auth-login", "--mode", "bridge", "--confirm-legacy-pause"],
    { T_JIRA_BRIDGE_CONFIG: join(f.dir, "absent-bridge.json") }
  );
  assert.notEqual(result.code, 0);
  assert.equal(result.body.error.code, "bridge_config_missing");
  assert.equal(result.body.mode, "bridge");
  assert.equal(existsSync(join(f.dir, "state")), false);
});

test("bridge activation forwards only the explicit flag and validated digest", (t) => {
  const b = bridgeRoute(t, { exit: 1, body: { ok: false } });
  const args = ["auth-login", "--mode", "bridge", "--activate-profile"];
  const pin = ["--expected-profile-sha256", "a".repeat(64)];
  for (const invalid of [
    args,
    [...args, ...pin, "--confirm-legacy-pause"],
    [...args, pin[0], "synthetic-secret"],
    [...args.slice(0, 3), ...pin],
  ])
    assert.equal(b.call(invalid).code, 2);
  b.call([...args, ...pin]);
  assert.deepEqual(b.request().logical.slice(-6), [
    "auth-login",
    "--activate-profile",
    ...pin,
    "--mode",
    "lenovo-local",
  ]);
  assert.deepEqual(b.request().env, {});
});
