import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, rmSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { createHash } from "node:crypto";
import {
  createSessionManager,
  ManagedAuthError,
  loginResponse,
} from "../../scripts/t-jira-auth-core.mjs";
import { runProvider } from "../../scripts/t-jira-auth-provider.mjs";

function fixture() {
  let saved = null,
    generation = "worker-1",
    clock = 1000,
    good = true,
    count = 0;
  const vault = {
    load: () => saved,
    save: (x) => {
      saved = structuredClone(x);
    },
    clear: () => {
      saved = null;
    },
    invalidate: (id) => {
      if (saved?.id === id) saved = null;
    },
    exclusive: (fn) => fn(),
  };
  const manager = () =>
    createSessionManager({
      vault,
      epoch: () => generation,
      binding: "fixture-config",
      account: "fixture",
      now: () => clock,
      loginPages: ["https://id.example.invalid/login"],
      provider: async () => {
        count++;
        return {
          cookie: "JSESSIONID=synthetic-cookie",
          expiresAt: clock + 1000,
        };
      },
      verify: async (options, account) =>
        good &&
        account === "fixture" &&
        options.cookie === "JSESSIONID=synthetic-cookie",
      fetchImpl: async () => new Response("{}", { status: good ? 200 : 401 }),
    });
  return {
    manager,
    get saved() {
      return saved;
    },
    get count() {
      return count;
    },
    restart: () => {
      generation = "worker-2";
    },
    expire: () => {
      clock += 1001;
    },
    deny: () => {
      good = false;
    },
  };
}
const required = (e) =>
  e instanceof ManagedAuthError && e.code === "JIRA_AUTH_REQUIRED";
test("explicit login, safe receipt, reuse across managers and local closure", async () => {
  const f = fixture();
  assert.throws(() => f.manager().options(), required);
  const receipt = await f.manager().login();
  assert.equal(receipt.verified, true);
  assert.ok(!JSON.stringify(receipt).includes("synthetic-cookie"));
  assert.equal((await f.manager().check()).outcome, "authenticated");
  assert.equal(f.manager().options().cookie, "JSESSIONID=synthetic-cookie");
  assert.equal(f.count, 1);
  assert.equal((await f.manager().close()).outcome, "closed");
  assert.throws(() => f.manager().options(), required);
});
test("worker restart and expiry refuse without relogin", async () => {
  for (const action of ["restart", "expire"]) {
    const f = fixture();
    await f.manager().login();
    f[action]();
    assert.throws(() => f.manager().options(), required);
    assert.equal(f.count, 1);
  }
});
test("unverified login never stores a session; 401 returns stable failure", async () => {
  const f = fixture();
  f.deny();
  await assert.rejects(f.manager().login(), required);
  assert.equal(f.saved, null);
  const g = fixture();
  await g.manager().login();
  g.deny();
  await assert.rejects(
    g
      .manager()
      .options()
      .fetchImpl(new URL("https://jira3.tcsbank.ru/rest/api/2/myself"), {}),
    required
  );
  assert.equal(g.count, 1);
  assert.equal(g.saved, null);
  assert.throws(() => g.manager().options(), required);
});
test("only known login pages or 401 are classified as auth; never follow redirects here", () => {
  const url = "https://jira3.tcsbank.ru/rest/api/2/myself",
    pages = ["https://id.example.invalid/login"];
  assert.ok(
    loginResponse(
      new Response(null, {
        status: 302,
        headers: { location: pages[0] + "?secret=synthetic" },
      }),
      url,
      pages
    )
  );
  assert.equal(
    loginResponse(
      new Response(null, {
        status: 302,
        headers: { location: "https://other.invalid/login" },
      }),
      url,
      pages
    ),
    false
  );
  assert.equal(
    loginResponse(new Response(null, { status: 403 }), url, pages),
    false
  );
});
test("local provider process uses explicit file, protected OTP callback and discards diagnostics", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-fixture-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs"),
    password = join(dir, "password.txt");
  writeFileSync(password, "synthetic-password\n");
  writeFileSync(
    adapter,
    `export async function login({account,password,requestOtp}) {
    console.log(password); console.error('synthetic-diagnostic');
    if(account !== 'fixture' || password !== 'synthetic-password' || await requestOtp() !== '123456') throw Error(password);
    return {cookie:'JSESSIONID=synthetic-cookie'};
  }`
  );
  let prompts = 0;
  const config = {
    account: "fixture",
    adapter,
    password,
    sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
  };
  const value = await runProvider(
    config,
    async () => {
      prompts++;
      return "123456";
    },
    { timeoutMs: 5000 }
  );
  assert.equal(value.cookie, "JSESSIONID=synthetic-cookie");
  assert.equal(prompts, 1);
  await assert.rejects(
    runProvider(
      { ...config, sha: "0".repeat(64) },
      async () => {
        throw Error("must not prompt");
      },
      { timeoutMs: 5000 }
    ),
    (e) =>
      e.code === "JIRA_AUTH_LOGIN_FAILED" &&
      e.stage === "provider-startup" &&
      !e.message.includes("synthetic")
  );
});
test("provider cancellation never returns credentials", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-cancel-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs"),
    password = join(dir, "password.txt");
  writeFileSync(password, "synthetic-password");
  writeFileSync(
    adapter,
    "export async function login({requestOtp}) { await requestOtp(); return {cookie:'JSESSIONID=unused'}; }"
  );
  await assert.rejects(
    runProvider(
      {
        account: "fixture",
        adapter,
        password,
        sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
      },
      async () => {
        throw Error("cancel");
      },
      { timeoutMs: 5000 }
    ),
    (e) => e.code === "JIRA_AUTH_LOGIN_FAILED"
  );
});

test("adapter cannot claim provider-startup after credential submission", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-startup-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs"),
    password = join(dir, "password.txt");
  writeFileSync(password, "synthetic-password");
  const config = { account: "fixture", adapter, password };
  const generic = (e) =>
    e.code === "JIRA_AUTH_LOGIN_FAILED" && e.stage === undefined;
  writeFileSync(
    adapter,
    `export async function login() {
    const failure = new Error("synthetic");
    failure.detail = {stage:"provider-startup",reason:"config"};
    throw failure;
  }`
  );
  config.sha = createHash("sha256").update(readFileSync(adapter)).digest("hex");
  await assert.rejects(
    runProvider(config, async () => "123456", { timeoutMs: 5000 }),
    generic
  );
  // A raw message from adapter code must not restore pre-credential trust.
  writeFileSync(
    adapter,
    `export function login() {
    process.send({type:"failure",diagnostic:{stage:"provider-startup",reason:"config"}});
    return new Promise(()=>{});
  }`
  );
  config.sha = createHash("sha256").update(readFileSync(adapter)).digest("hex");
  await assert.rejects(
    runProvider(config, async () => "123456", { timeoutMs: 5000 }),
    generic
  );
});

test("worker changed during login refuses publication", async () => {
  let saved = null,
    generation = "before";
  const manager = createSessionManager({
    vault: {
      load: () => saved,
      save: (x) => {
        saved = x;
      },
      exclusive: (fn) => fn(),
    },
    epoch: () => generation,
    binding: "fixture",
    account: "fixture",
    provider: async () => ({ cookie: "JSESSIONID=synthetic" }),
    verify: async () => {
      generation = "after";
      return true;
    },
  });
  await assert.rejects(
    manager.login(),
    (e) => e.code === "JIRA_AUTH_WORKER_CHANGED"
  );
  assert.equal(saved, null);
});
test("invalidated old in-flight session cannot erase replacement", async () => {
  const f = fixture();
  await f.manager().login();
  const old = f.manager().options();
  await f.manager().login();
  const replacement = f.saved.id;
  f.deny();
  await assert.rejects(
    old.fetchImpl(new URL("https://jira3.tcsbank.ru/rest/api/2/myself"), {}),
    required
  );
  assert.equal(f.saved.id, replacement);
});

test("same HTTP transport preserves typed read expiry and uncertain write, no automatic replay", async () => {
  const { JiraTransport, JiraAmbiguousOutcome } =
    await import("../../scripts/jira_protocol/protocol.mjs");
  let saved = null,
    available = true,
    writes = 0,
    logins = 0,
    observed = false;
  const manager = () =>
    createSessionManager({
      vault: {
        load: () => saved,
        save: (x) => {
          saved = x;
        },
        clear: () => {
          saved = null;
        },
        invalidate: (id) => {
          if (saved?.id === id) saved = null;
        },
        exclusive: (fn) => fn(),
      },
      epoch: () => "worker",
      binding: "fixture",
      account: "fixture",
      provider: async () => {
        logins++;
        available = true;
        return { cookie: "JSESSIONID=synthetic" };
      },
      verify: async (options) =>
        (
          await new JiraTransport(options).request({
            path: "/rest/api/2/myself",
          })
        ).payload.active === true,
      fetchImpl: async (url, opts) => {
        if (opts.method === "POST") {
          writes++;
          observed = true;
          available = false;
          return new Response(null, { status: 401 });
        }
        if (!available) return new Response(null, { status: 401 });
        return new Response(JSON.stringify({ active: true, observed }), {
          status: 200,
        });
      },
    });
  await manager().login();
  const transport = new JiraTransport(manager().options());
  await assert.rejects(
    transport.request({
      method: "POST",
      path: "/rest/api/2/issue/LEL-1/comment",
      mutation: true,
    }),
    (e) => e instanceof JiraAmbiguousOutcome && e.code === "JIRA_AUTH_REQUIRED"
  );
  assert.equal(transport.authRequired, true);
  assert.equal(writes, 1);
  assert.equal(logins, 1);
  await assert.rejects(
    transport.request({ path: "/rest/api/2/myself" }),
    required
  );
  assert.throws(() => manager().options(), required);
  await manager().login();
  const readback = await new JiraTransport(manager().options()).request({
    path: "/rest/api/2/issue/LEL-1/comment",
  });
  assert.equal(readback.payload.observed, true);
  assert.equal(writes, 1);
  assert.equal(logins, 2);
});

test("protected OTP input restores mode and never echoes the value", async () => {
  const { EventEmitter } = await import("node:events");
  const { requestOtp } = await import("../../scripts/t-jira-auth-local.mjs");
  const input = new EventEmitter();
  input.isTTY = true;
  input.isRaw = false;
  input.setRawMode = (mode) => {
    input.isRaw = mode;
  };
  input.resume = () => {};
  input.pause = () => {};
  let printed = "";
  const output = {
    isTTY: true,
    write: (text) => {
      printed += text;
    },
  };
  const pending = requestOtp(new AbortController().signal, input, output);
  assert.equal(input.isRaw, true);
  input.emit("data", "123456\r");
  assert.equal(await pending, "123456");
  assert.equal(input.isRaw, false);
  assert.ok(!printed.includes("123456"));
  const controller = new AbortController();
  const cancelled = requestOtp(controller.signal, input, output);
  controller.abort();
  await assert.rejects(cancelled, (e) => e.code === "JIRA_AUTH_LOGIN_FAILED");
  assert.equal(input.isRaw, false);
});
test("recovery guidance is status, local operator login, same-id resume and never confirm", async () => {
  const { loginActions } = await import("../../scripts/t-jira-auth-core.mjs");
  const actions = loginActions("original-op");
  assert.deepEqual(
    actions.map((x) => x.argv[0]),
    ["status", "auth-login", "resume"]
  );
  assert.equal(actions[2].argv[2], "original-op");
});

test("managed fetch refuses foreign origin and always uses manual redirects", async () => {
  let saved,
    calls = 0;
  const manager = createSessionManager({
    vault: {
      load: () => saved,
      save: (x) => {
        saved = x;
      },
      exclusive: (fn) => fn(),
    },
    epoch: () => "worker",
    binding: "profile",
    account: "fixture",
    provider: async () => ({ cookie: "JSESSIONID=synthetic" }),
    verify: async () => true,
    fetchImpl: async (_url, opts) => {
      calls++;
      assert.equal(opts.redirect, "manual");
      return new Response("{}", { status: 200 });
    },
  });
  await manager.login();
  await assert.rejects(
    manager
      .options()
      .fetchImpl(new URL("https://other.invalid/"), { redirect: "follow" }),
    (e) => e.code === "JIRA_AUTH_CONFIG"
  );
  assert.equal(calls, 0);
  await manager
    .options()
    .fetchImpl(new URL("https://jira3.tcsbank.ru/rest/api/2/myself"), {
      redirect: "follow",
    });
  assert.equal(calls, 1);
});
test("provider result without a successful terminal exit cannot authorize a session", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-abort-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const adapter = join(dir, "provider.mjs"),
    password = join(dir, "password.txt");
  writeFileSync(password, "synthetic-password");
  writeFileSync(
    adapter,
    "export function login() { process.send({type:'result',value:{cookie:'JSESSIONID=synthetic'}},()=>process.exit(1));return new Promise(()=>{}); }"
  );
  await assert.rejects(
    runProvider(
      {
        account: "fixture",
        adapter,
        password,
        sha: createHash("sha256").update(readFileSync(adapter)).digest("hex"),
      },
      async () => "123456",
      { timeoutMs: 5000 }
    ),
    (e) => e.code === "JIRA_AUTH_LOGIN_FAILED"
  );
});

test("managed write receipt retains unknown state and original operation identity", async () => {
  const { managedWriteReceipt } =
    await import("../../scripts/t-jira-auth-core.mjs");
  const original = {
    state: "Unknown",
    op_id: "original-op",
    observation: { commentId: "77" },
  };
  const result = managedWriteReceipt(
    original,
    { authRequired: true },
    "original-op"
  );
  assert.equal(result.state, "Unknown");
  assert.equal(result.op_id, "original-op");
  assert.deepEqual(result.observation, original.observation);
  assert.equal(result.error.code, "JIRA_AUTH_REQUIRED");
  assert.deepEqual(
    result.next_actions.map((x) => x.argv[0]),
    ["status", "auth-login", "resume"]
  );
  assert.equal(managedWriteReceipt(original, {}, "original-op"), original);
});
