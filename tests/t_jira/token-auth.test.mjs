import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  createTokenProvider,
  dpEnvironment,
  resolveDp,
  runBounded,
} from "../../scripts/jira_protocol/dp-token.mjs";
import { JiraSessionError } from "../../scripts/t-jira-session.mjs";
import { JIRA_EXECUTOR } from "../../scripts/t-jira-executor.mjs";
import { JiraTransport, confirmationDigest } from "../../scripts/jira_protocol/protocol.mjs";
import { operationStore } from "../../scripts/t-jira-store.mjs";

const SECRET = "fixture-secret-token-value";

function provider(values, env = {}) {
  const calls = [];
  const token = createTokenProvider({
    env,
    resolveExecutable: () => "trusted-dp.exe",
    run: async (exe, argv, options) => {
      calls.push({ exe, argv, options });
      const value = values.shift();
      return Buffer.from(value);
    },
  });
  return { token, calls };
}

const code = (expected) => (error) => {
  assert.ok(error instanceof JiraSessionError);
  assert.equal(error.code, expected);
  assert.ok(!JSON.stringify(error).includes(SECRET));
  return true;
};

test("token provider runs only dp auth print-token and caches the value", async () => {
  const { token, calls } = provider([`${SECRET}\n`], { USERPROFILE: "fixture" });
  assert.equal(await token(), SECRET);
  assert.equal(await token(), SECRET);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].exe, "trusted-dp.exe");
  assert.deepEqual(calls[0].argv, ["auth", "print-token"]);
  assert.equal(calls[0].options.env.DP_NO_WARNINGS, "true");
  assert.equal(calls[0].options.env.USERPROFILE, "fixture");
});

test("invalid token output fails closed without exposing it", async () => {
  for (const value of ["", "   ", `${SECRET} extra`, `${SECRET}\nsecond`, "x".repeat(65_537)]) {
    await assert.rejects(provider([value]).token(), code("JIRA_TOKEN_INVALID"));
  }
});

test("dp child environment never inherits a Jira credential", () => {
  const env = dpEnvironment({
    JIRA_TOKEN: SECRET,
    JIRA_TEST_TOKEN: SECRET,
    JIRA_SESSION_COOKIE: SECRET,
    JIRA_ATL_TOKEN: SECRET,
    T_JIRA_LEGACY_SESSION_COOKIE: SECRET,
    T_JIRA_LEGACY_ATL_TOKEN: SECRET,
    USERPROFILE: "fixture",
  });
  assert.equal(env.USERPROFILE, "fixture");
  assert.equal(env.DP_NO_WARNINGS, "true");
  assert.equal(JSON.stringify(env).includes(SECRET), false);
});

test("dp resolution refuses relative, UNC and non-dp candidates", () => {
  assert.throws(
    () => resolveDp({ T_JIRA_DP_EXE: "dp.exe" }),
    code("JIRA_TOKEN_DP_MISSING")
  );
  assert.throws(
    () => resolveDp({ T_JIRA_DP_EXE: "\\\\server\\share\\dp.exe" }),
    code("JIRA_TOKEN_DP_MISSING")
  );
  assert.throws(
    () => resolveDp({ T_JIRA_DP_EXE: "C:\\missing\\spirit.exe" }),
    code("JIRA_TOKEN_DP_MISSING")
  );
});

test("real token subprocess keeps argv as data, closes stdin and bounds failures", async () => {
  const raw = await runBounded(process.execPath, [
    "-e",
    "process.stdin.resume(); process.stdin.on('end',()=>process.stdout.write(process.argv[1]))",
    "тест; $(echo nope)",
  ]);
  assert.equal(raw.toString("utf8"), "тест; $(echo nope)");

  await assert.rejects(
    runBounded(process.execPath, ["-e", "process.exit(1)"]),
    code("JIRA_TOKEN_FAILED")
  );
  for (const stream of ["stdout", "stderr"]) {
    await assert.rejects(
      runBounded(
        process.execPath,
        ["-e", `process.${stream}.write('x'.repeat(4096))`],
        { maxBuffer: 128 }
      ),
      code("JIRA_TOKEN_OUTPUT_LIMIT")
    );
  }
  await assert.rejects(
    runBounded(process.execPath, ["-e", "setTimeout(()=>{}, 10000)"], {
      timeout: 50,
    }),
    code("JIRA_TOKEN_TIMEOUT")
  );
  await assert.rejects(
    runBounded("missing-dp-fixture-123456", []),
    code("JIRA_TOKEN_SPAWN")
  );
});

function assignTransport({ loseWrite = false } = {}) {
  const calls = [];
  let assignee = "old.user";
  return {
    calls,
    async request(request) {
      calls.push(request);
      if (request.path.endsWith("/issue/details.json"))
        return { payload: { key: "LEL-1", id: 1, isSubtask: false } };
      if (request.method === "PUT" && request.path === "/rest/api/2/issue/LEL-1/assignee") {
        if (loseWrite) throw new Error("response lost after dispatch");
        assignee = request.json.name;
        return { payload: null };
      }
      if (request.path === "/rest/api/2/issue/LEL-1")
        return {
          payload: {
            key: "LEL-1",
            id: "1",
            fields: {
              status: { id: "1", name: "Open" },
              assignee: assignee ? { name: assignee } : null,
              project: { id: "10848", key: "LEL" },
              issuetype: { id: "10100", name: "Task" },
            },
          },
        };
      throw new Error(`unexpected ${request.path}`);
    },
    writes: () => calls.filter((call) => call.mutation).length,
  };
}

const historicalAssign = confirmationDigest({
  kind: "assign",
  issueKey: "LEL-1",
  assignee: "alice",
});

test("new plans bind a distinct Bearer confirmation and ignore historical digests", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-binding-"));
  try {
    const store = operationStore(dir);
    const transport = assignTransport();
    const plan = await store.planWrite("op", transport, "assign", {
      issueKey: "LEL-1",
      assignee: "alice",
    });
    assert.equal(plan.executor, JIRA_EXECUTOR);
    assert.equal(plan.executor, "bearer");
    assert.notEqual(plan.confirmation, historicalAssign);
    const stored = JSON.parse(
      await (await import("node:fs/promises")).readFile(
        join(dir, "op.plan.json"),
        "utf8"
      )
    );
    assert.equal(stored.executor, "bearer");
    assert.equal(stored.operationConfirmation, historicalAssign);

    // A historical digest from the retired cookie executor is not accepted.
    await assert.rejects(
      store.confirm("op", historicalAssign, transport),
      /Confirmation digest does not match/
    );
    assert.equal(transport.writes(), 0);

    const done = await store.confirm("op", plan.confirmation, transport);
    assert.equal(done.state, "Completed");
    assert.equal(transport.writes(), 1);
    const replay = await store.confirm("op", plan.confirmation, transport);
    assert.equal(replay.state, "Completed");
    assert.equal(transport.writes(), 1);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("assignment completes after a Jira PUT 204 and verified readback", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-assign-204-"));
  try {
    const store = operationStore(dir);
    const fixture = assignTransport();
    const transport = new JiraTransport({
      token: SECRET,
      fetchImpl: async (url, { method, body }) => {
        const path = url.pathname;
        const { payload } = await fixture.request({
          method,
          path,
          json: body ? JSON.parse(body) : undefined,
          mutation: method === "PUT",
        });
        return method === "PUT"
          ? new Response(null, { status: 204 })
          : Response.json(payload);
      },
    });
    const plan = await store.planWrite("assign-204", transport, "assign", {
      issueKey: "LEL-1",
      assignee: "alice",
    });

    assert.equal(fixture.writes(), 0);
    const result = await store.confirm("assign-204", plan.confirmation, transport);
    assert.equal(result.state, "Completed");
    assert.equal(fixture.writes(), 1);
    assert.equal(fixture.calls.at(-1).method, "GET");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("historical and plugin-era plans are refused before any mutation", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-historical-"));
  try {
    const store = operationStore(dir);
    const transport = assignTransport();
    const variants = {
      unbound: { kind: "assign", args: { issueKey: "LEL-1", assignee: "alice" }, confirmation: historicalAssign },
      spirit: { kind: "assign", args: { issueKey: "LEL-1", assignee: "alice" }, executor: "spirit", confirmation: historicalAssign },
    };
    for (const [id, plan] of Object.entries(variants)) {
      await writeFile(join(dir, `${id}.plan.json`), JSON.stringify(plan));
      await assert.rejects(
        store.confirm(id, historicalAssign, transport),
        code("JIRA_EXECUTOR_MISMATCH")
      );
      assert.equal(transport.writes(), 0, id);
      assert.equal(transport.calls.length, 0, id);
      assert.equal((await store.status(id)).state, "AwaitingConfirmation", id);
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("unknown recovery of a historical plan is refused and never writes", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-historical-unknown-"));
  try {
    const store = operationStore(dir);
    const transport = assignTransport();
    await writeFile(
      join(dir, "old.plan.json"),
      JSON.stringify({
        kind: "assign",
        args: { issueKey: "LEL-1", assignee: "alice" },
        confirmation: historicalAssign,
      })
    );
    await writeFile(join(dir, "old.claim.json"), JSON.stringify({ claimed: true }));
    assert.equal((await store.status("old")).state, "Unknown");
    assert.equal(
      (await store.status("old")).next_actions,
      undefined,
      "retired plan must not advertise resume"
    );
    await assert.rejects(store.resume("old", () => transport), code("JIRA_EXECUTOR_MISMATCH"));
    assert.equal(transport.calls.length, 0);
    assert.equal(transport.writes(), 0);
    assert.equal((await store.status("old")).state, "Unknown");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test("unknown Bearer operation stays read-only on resume", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-unknown-bearer-"));
  try {
    const store = operationStore(dir);
    const planTransport = assignTransport();
    const plan = await store.planWrite("lost", planTransport, "assign", {
      issueKey: "LEL-1",
      assignee: "alice",
    });
    const lost = await store.confirm("lost", plan.confirmation, assignTransport({ loseWrite: true }));
    assert.equal(lost.state, "Unknown");
    const reads = assignTransport();
    const resumed = await store.resume("lost", () => reads);
    assert.equal(resumed.state, "Unknown");
    assert.equal(reads.writes(), 0);
    assert.equal((await store.status("lost")).state, "Unknown");
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});


test("managed, manual and Bearer plans cannot cross authentication modes", async () => {
  const dir = await mkdtemp(join(tmpdir(), "t-jira-mode-binding-"));
  try {
    const managed = operationStore(dir, {executor:"managed"});
    const bearer = operationStore(dir, {executor:"bearer"});
    const manual = operationStore(dir, {executor:"manual"});
    const args = { issueKey:"LEL-1", assignee:"alice" };
    const plan = await managed.planWrite("managed-plan", assignTransport(), "assign", args);
    assert.equal(plan.executor, "managed");
    for (const store of [bearer, manual]) {
      await assert.rejects(store.confirm("managed-plan",plan.confirmation,
        () => { throw Error("must not resolve credentials"); }),code("JIRA_EXECUTOR_MISMATCH"));
    }
    const io = assignTransport();
    assert.equal((await managed.confirm("managed-plan",plan.confirmation,io)).state,"Completed");
    assert.equal(io.writes(),1);
    assert.equal((await managed.confirm("managed-plan",plan.confirmation,
      () => { throw Error("cached confirmation must stay offline"); })).state,"Completed");
    const unknown = await managed.planWrite("unknown",assignTransport(),"assign",args);
    const lost = assignTransport({loseWrite:true});
    assert.equal((await managed.confirm("unknown",unknown.confirmation,lost)).state,"Unknown");
    assert.equal((await bearer.status("unknown")).executor,"managed");
    await assert.rejects(bearer.resume("unknown",() => { throw Error("no cross-mode readback"); }),code("JIRA_EXECUTOR_MISMATCH"));
    assert.equal(lost.writes(),1);
  } finally { await rm(dir,{recursive:true,force:true}); }
});
