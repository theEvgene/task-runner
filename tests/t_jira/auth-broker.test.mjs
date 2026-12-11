import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { fork, spawnSync } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  statSync,
  writeFileSync,
  rmSync,
  readdirSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { once } from "node:events";
import {
  startBroker,
  brokerCall,
  callSync,
  helperEnv,
} from "../../scripts/t-jira-auth-broker.mjs";
import { hasBlockedRuntime } from "../../scripts/t-jira-auth-local.mjs";

const recordFor = (id = "first", clock = Date.now()) => ({
  id,
  binding: "profile",
  epoch: "worker-1",
  expiresAt: clock + 60000,
  cookie: "JSESSIONID=synthetic-cookie",
});
const required = (error) => error.code === "JIRA_AUTH_REQUIRED";
const unavailable = (error) => error.code === "JIRA_AUTH_LOCAL_UNAVAILABLE";
async function fixture(t) {
  const key = randomBytes(32);
  let epoch = "worker-1",
    clock = Date.now();
  const server = await startBroker({
    key,
    port: 0,
    record: recordFor("first", clock),
    binding: "profile",
    epoch: () => epoch,
    now: () => clock,
    heartbeatMs: 100,
  });
  t.after(() => server.close());
  return {
    server,
    key,
    get clock() {
      return clock;
    },
    restart: () => {
      epoch = "worker-2";
    },
    expire: () => {
      clock += 60001;
    },
    call: (request, accessKey = key) =>
      brokerCall({ key: accessKey, port: server.port, request }),
  };
}
test("real local TLS-PSK broker authenticates clients and never listens on external interfaces", async (t) => {
  const f = await fixture(t);
  assert.equal(f.server.server.address().address, "127.0.0.1");
  await assert.rejects(
    f.call({ action: "load" }, randomBytes(32)),
    unavailable
  );
  assert.equal(
    (await f.call({ action: "load" })).record.cookie,
    "JSESSIONID=synthetic-cookie"
  );
  assert.equal((await f.call({ action: "clear" })).ok, true);
  await assert.rejects(f.call({ action: "load" }), required);
});
test("replacement is bound to the same worker/profile; stale invalidation cannot erase it", async (t) => {
  const f = await fixture(t);
  const wrong = { ...recordFor("other", f.clock), epoch: "foreign" };
  assert.equal((await f.call({ action: "replace", record: wrong })).ok, false);
  const next = recordFor("next", f.clock);
  assert.equal((await f.call({ action: "replace", record: next })).ok, true);
  assert.equal((await f.call({ action: "invalidate", id: "first" })).ok, true);
  assert.equal((await f.call({ action: "load" })).record.id, "next");
  assert.equal((await f.call({ action: "invalidate", id: "next" })).ok, true);
  await assert.rejects(f.call({ action: "load" }), required);
});
test("worker restart or expiry invalidates the broker before another load", async (t) => {
  for (const change of ["restart", "expire"]) {
    const f = await fixture(t);
    f[change]();
    try {
      assert.equal(
        (await f.call({ action: "load" })).code,
        "JIRA_AUTH_REQUIRED"
      );
    } catch (error) {
      assert.ok(required(error));
    }
    await assert.rejects(f.call({ action: "load" }), required);
  }
});
test("synchronous transport factory retrieves the volatile record across actual processes", async (t) => {
  const key = randomBytes(32),
    dir = mkdtempSync(join(tmpdir(), "auth-broker-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const fixture = join(dir, "server.mjs");
  writeFileSync(
    fixture,
    `import { startBroker } from ${JSON.stringify(new URL("../../scripts/t-jira-auth-broker.mjs", import.meta.url).href)};
    process.once('message', async ({key,record})=>{
      const b=await startBroker({key:Buffer.from(key,'base64'),port:0,record,binding:'profile',epoch:()=> 'worker-1'});
      b.server.once('close',()=>process.disconnect());process.send({port:b.port});
    });`
  );
  const child = fork(fixture, [], {
    stdio: ["ignore", "ignore", "ignore", "ipc"],
  });
  t.after(() => {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  });
  child.send({ key: key.toString("base64"), record: recordFor() });
  const [{ port }] = await once(child, "message");
  assert.equal(callSync(key, port, { action: "load" }).record.id, "first");
  assert.throws(
    () => callSync(randomBytes(32), port, { action: "load" }),
    unavailable
  );
  assert.equal(callSync(key, port, { action: "clear" }).ok, true);
  assert.deepEqual(readdirSync(dir), ["server.mjs"]);
  assert.throws(() => callSync(key, port, { action: "load" }), required);
});
async function standbyFixture(t, { heartbeatMs = 100 } = {}) {
  const key = randomBytes(32);
  let epoch = "worker-1",
    clock = Date.now();
  const server = await startBroker({
    key,
    port: 0,
    record: null,
    standby: true,
    binding: "profile",
    epoch: () => epoch,
    now: () => clock,
    heartbeatMs,
  });
  t.after(() => server.close());
  return {
    server,
    key,
    get clock() {
      return clock;
    },
    restart: () => {
      epoch = "worker-2";
    },
    expire: () => {
      clock += 60001;
    },
    call: (request, accessKey = key) =>
      brokerCall({ key: accessKey, port: server.port, request }),
  };
}
const waitClosed = (server) =>
  server.listening ? once(server, "close") : Promise.resolve();
test("standby broker starts empty, answers ping and keeps serving load misses", async (t) => {
  const f = await standbyFixture(t);
  assert.deepEqual(await f.call({ action: "ping" }), {
    ok: true,
    standby: true,
    authenticated: false,
  });
  assert.deepEqual(await f.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });
  assert.equal(f.server.server.listening, true);
  assert.deepEqual(await f.call({ action: "ping" }), {
    ok: true,
    standby: true,
    authenticated: false,
  });
});
test("standby broker accepts a replacement and reuses it", async (t) => {
  const f = await standbyFixture(t);
  const record = recordFor("first", f.clock);
  assert.equal((await f.call({ action: "replace", record })).ok, true);
  assert.deepEqual((await f.call({ action: "load" })).record, record);
  assert.deepEqual(await f.call({ action: "ping" }), {
    ok: true,
    standby: true,
    authenticated: true,
  });
});
test("standby clear and stale invalidation keep the broker alive for replacement", async (t) => {
  const f = await standbyFixture(t);
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("first", f.clock) }))
      .ok,
    true
  );
  assert.equal((await f.call({ action: "clear" })).ok, true);
  assert.deepEqual(await f.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("second", f.clock) }))
      .ok,
    true
  );
  assert.equal((await f.call({ action: "invalidate", id: "first" })).ok, true);
  assert.equal((await f.call({ action: "load" })).record.id, "second");
  assert.equal((await f.call({ action: "invalidate", id: "second" })).ok, true);
  assert.deepEqual(await f.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("third", f.clock) }))
      .ok,
    true
  );
  assert.equal(f.server.server.listening, true);
});
test("standby expiry evicts the saved session but keeps the broker alive", async (t) => {
  const f = await standbyFixture(t);
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("first", f.clock) }))
      .ok,
    true
  );
  f.expire();
  assert.deepEqual(await f.call({ action: "load" }), {
    ok: false,
    code: "JIRA_AUTH_REQUIRED",
  });
  assert.equal(f.server.server.listening, true);
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("fresh", f.clock) }))
      .ok,
    true
  );
  assert.equal((await f.call({ action: "load" })).record.id, "fresh");
});
test("standby heartbeat evicts an expired session without stopping", async (t) => {
  const f = await standbyFixture(t, { heartbeatMs: 20 });
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("first", f.clock) }))
      .ok,
    true
  );
  f.expire();
  await new Promise((resolve) => setTimeout(resolve, 200));
  assert.equal(f.server.server.listening, true);
  assert.deepEqual(await f.call({ action: "ping" }), {
    ok: true,
    standby: true,
    authenticated: false,
  });
});
test("standby worker epoch change refuses requests and closes cleanly", async (t) => {
  for (const change of ["load", "replace"]) {
    const f = await standbyFixture(t);
    if (change === "load")
      assert.equal(
        (
          await f.call({
            action: "replace",
            record: recordFor("first", f.clock),
          })
        ).ok,
        true
      );
    f.restart();
    assert.deepEqual(
      await f.call({ action: change, record: recordFor("next", f.clock) }),
      { ok: false, code: "JIRA_AUTH_REQUIRED" }
    );
    await waitClosed(f.server.server);
    await assert.rejects(f.call({ action: "load" }), required);
  }
  const f = await standbyFixture(t, { heartbeatMs: 20 });
  f.restart();
  await waitClosed(f.server.server);
  await assert.rejects(f.call({ action: "ping" }), required);
});
test("standby replacement rejects mismatched binding or epoch without overwriting", async (t) => {
  const f = await standbyFixture(t);
  assert.equal(
    (await f.call({ action: "replace", record: recordFor("good", f.clock) }))
      .ok,
    true
  );
  const wrongBinding = {
    ...recordFor("bad-binding", f.clock),
    binding: "other",
  };
  const wrongEpoch = { ...recordFor("bad-epoch", f.clock), epoch: "foreign" };
  assert.deepEqual(await f.call({ action: "replace", record: wrongBinding }), {
    ok: false,
    code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
  });
  assert.deepEqual(await f.call({ action: "replace", record: wrongEpoch }), {
    ok: false,
    code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
  });
  assert.equal((await f.call({ action: "load" })).record.id, "good");
});
test("standby start and legacy start both fail closed on invalid inputs", async (t) => {
  const key = randomBytes(32);
  await assert.rejects(
    startBroker({
      key,
      port: 0,
      standby: true,
      binding: "",
      epoch: () => "worker-1",
    }),
    unavailable
  );
  await assert.rejects(
    startBroker({
      key,
      port: 0,
      record: null,
      standby: true,
      binding: "profile",
      epoch: () => {
        throw new Error("boom");
      },
    }),
    unavailable
  );
  await assert.rejects(
    startBroker({
      key,
      port: 0,
      record: null,
      standby: true,
      binding: "profile",
      epoch: () => "",
    }),
    unavailable
  );
  await assert.rejects(
    startBroker({
      key,
      port: 0,
      record: null,
      binding: "profile",
      epoch: () => "worker-1",
    }),
    unavailable
  );
});
// A caller process may inherit diagnostic TLS key logging. Serving PSK sessions
// there would write key material to disk, so the runtime is rejected outright.
test("helper env strips diagnostic key logging and legacy token secrets", () => {
  const polluted = {
    PATH: "C:\\Windows",
    NODE_OPTIONS: "--tls-keylog=C:\\leak.log",
    NODE_DEBUG: "tls",
    NODE_DEBUG_NATIVE: "tls",
    SSLKEYLOGFILE: "C:\\leak.log",
    NODE_TLS_REJECT_UNAUTHORIZED: "0",
    JIRA_SESSION_COOKIE: "secret",
    JIRA_ATL_TOKEN: "secret",
    T_JIRA_LEGACY_SESSION_COOKIE: "secret",
    T_JIRA_LEGACY_ATL_TOKEN: "secret",
    JIRA_TOKEN: "secret",
  };
  assert.deepEqual(helperEnv(polluted), { PATH: "C:\\Windows" });
  assert.equal(hasBlockedRuntime(polluted, []), true);
  assert.equal(hasBlockedRuntime({ PATH: "C:\\Windows" }, []), false);
  assert.equal(
    hasBlockedRuntime({ PATH: "C:\\Windows" }, ["--tls-keylog=C:\\leak.log"]),
    true
  );
  assert.equal(
    hasBlockedRuntime({ PATH: "C:\\Windows" }, ["--inspect=127.0.0.1:9229"]),
    true
  );
});
test("a sanitized launch cannot observe inherited key logging settings", () => {
  const probe = spawnSync(
    process.execPath,
    [
      "-e",
      "process.stdout.write(JSON.stringify({options:process.env.NODE_OPTIONS??null,keylog:process.env.SSLKEYLOGFILE??null,args:process.execArgv}))",
    ],
    {
      encoding: "utf8",
      timeout: 30000,
      windowsHide: true,
      env: helperEnv({
        ...process.env,
        NODE_OPTIONS: "--tls-keylog=leak.log",
        SSLKEYLOGFILE: "leak.log",
      }),
    }
  );
  assert.equal(probe.status, 0);
  const seen = JSON.parse(probe.stdout);
  assert.equal(seen.options, null);
  assert.equal(seen.keylog, null);
  assert.deepEqual(
    seen.args.filter((value) => String(value).includes("tls-keylog")),
    []
  );
});
const script = fileURLToPath(
  new URL("../../scripts/t-jira-auth-local.mjs", import.meta.url)
);
const keylogBytes = (file) => (existsSync(file) ? statSync(file).size : 0);
test("PSK key logging does reach disk when a runtime is not sanitized", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-standby-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "control.log");
  const fixture = join(dir, "control.mjs");
  writeFileSync(
    fixture,
    `import { randomBytes } from "node:crypto";
    import { startBroker, brokerCall } from ${JSON.stringify(new URL("../../scripts/t-jira-auth-broker.mjs", import.meta.url).href)};
    const key = randomBytes(32);
    const broker = await startBroker({ key, port: 0, record: ${JSON.stringify(recordFor("control"))}, binding: "profile", epoch: () => "worker-1" });
    await brokerCall({ key, port: broker.port, request: { action: "load" } });
    await broker.close();`
  );
  const control = spawnSync(
    process.execPath,
    [`--tls-keylog=${file}`, fixture],
    {
      encoding: "utf8",
      timeout: 60000,
      windowsHide: true,
      env: helperEnv(process.env),
    }
  );
  assert.equal(control.status, 0, control.stderr);
  assert.ok(
    keylogBytes(file) > 0,
    "the keylog sink must be live for this proof"
  );
});
test("saving through the sanitized local client writes no key material from a key-logging caller", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-standby-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "caller.log"),
    key = randomBytes(32),
    record = recordFor("caller"),
    brokerModule = JSON.stringify(
      new URL("../../scripts/t-jira-auth-broker.mjs", import.meta.url).href
    ),
    localModule = JSON.stringify(
      new URL("../../scripts/t-jira-auth-local.mjs", import.meta.url).href
    );
  const brokerScript = join(dir, "server.mjs");
  writeFileSync(
    brokerScript,
    `import { startBroker } from ${brokerModule};
    process.once('message', async ({key}) => {
      const b = await startBroker({ key: Buffer.from(key, 'base64'), port: 0, record: null, standby: true, binding: 'profile', epoch: () => 'worker-1', heartbeatMs: 20 });
      b.server.once('close', () => process.disconnect());
      process.send({ port: b.port });
    });`
  );
  const broker = fork(brokerScript, [], {
    stdio: ["ignore", "ignore", "ignore", "ipc"],
  });
  t.after(() => {
    if (broker.exitCode === null && broker.signalCode === null) broker.kill();
  });
  broker.send({ key: key.toString("base64") });
  const [{ port }] = await once(broker, "message");
  // The caller inherits diagnostic TLS key logging and saves through the
  // production vault path, which must hand the PSK work to the sanitized
  // local client instead of opening TLS itself.
  const callerScript = join(dir, "caller.mjs");
  writeFileSync(
    callerScript,
    `import { vault } from ${localModule};
    let raw = "";
    for await (const chunk of process.stdin) raw += chunk;
    const { root, key, port, record } = JSON.parse(raw);
    const profile = { root, key: Buffer.from(key, "base64"), c: { brokerPort: port } };
    await vault(profile, null).save(record);`
  );
  const caller = spawnSync(
    process.execPath,
    [`--tls-keylog=${file}`, callerScript],
    {
      input: JSON.stringify({
        root: dir,
        key: key.toString("base64"),
        port,
        record,
      }),
      encoding: "utf8",
      timeout: 60000,
      windowsHide: true,
      env: helperEnv(process.env),
    }
  );
  assert.equal(caller.status, 0, caller.stderr);
  const loaded = await brokerCall({ key, port, request: { action: "load" } });
  assert.deepEqual(loaded.record, record);
  assert.equal(keylogBytes(file), 0, "the caller must log no key material");
});
test("standby child refuses inherited TLS key logging before any PSK session", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-standby-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const variants = [
    [
      "node-options",
      (file) => ({ env: { NODE_OPTIONS: `--tls-keylog=${file}` } }),
    ],
    ["ssl-key-log-file", (file) => ({ env: { SSLKEYLOGFILE: file } })],
    ["direct-flag", (file) => ({ args: [`--tls-keylog=${file}`] })],
  ];
  for (const [name, inject] of variants) {
    const file = join(dir, `${name}.log`);
    const extra = inject(file);
    const child = spawnSync(
      process.execPath,
      [...(extra.args ?? []), script, "--broker-standby-child"],
      {
        encoding: "utf8",
        timeout: 30000,
        windowsHide: true,
        env: {
          ...helperEnv(process.env),
          T_JIRA_AUTH_CONFIG: join(dir, "missing.json"),
          ...extra.env,
        },
      }
    );
    assert.equal(child.error, undefined, `${name} should exit, not hang`);
    assert.equal(child.status, 1, `${name} must fail closed`);
    assert.equal(keylogBytes(file), 0, `${name} must log no key material`);
  }
});
test("standby entrypoint keeps the caller runtime away from the PSK broker", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "auth-standby-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, "entrypoint.log");
  const parent = spawnSync(process.execPath, [script, "--broker-standby"], {
    encoding: "utf8",
    timeout: 60000,
    windowsHide: true,
    env: {
      ...process.env,
      NODE_OPTIONS: `--tls-keylog=${file}`,
      SSLKEYLOGFILE: file,
      T_JIRA_AUTH_CONFIG: join(dir, "missing.json"),
    },
  });
  assert.equal(parent.error, undefined);
  assert.equal(parent.status, 1);
  assert.equal(keylogBytes(file), 0);
});
