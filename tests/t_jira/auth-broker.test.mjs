import test from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { fork } from "node:child_process";
import { mkdtempSync, writeFileSync, rmSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { once } from "node:events";
import {
  startBroker,
  brokerCall,
  callSync,
} from "../../scripts/t-jira-auth-broker.mjs";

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
