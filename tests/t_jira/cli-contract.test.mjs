import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

const cli = "scripts/t-jira.mjs";

function makeEnv(dir, extra = {}) {
  return {
    ...process.env,
    JIRA_SESSION_COOKIE: "",
    T_JIRA_STATE_DIR: join(dir, "state"),
    T_JIRA_CHUNK_DIR: join(dir, "chunks"),
    T_JIRA_LOG_FILE: join(dir, "logs", "t-jira.jsonl"),
    ...extra,
  };
}

function runCli(args, env) {
  const res = spawnSync(process.execPath, [cli, ...args], {
    encoding: "utf8",
    env,
  });
  let json = null;
  try {
    json = JSON.parse(res.stdout);
  } catch {}
  return { status: res.status, stdout: res.stdout, stderr: res.stderr, json };
}

function runCliAsync(args, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...args], { env });
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", reject);
    child.on("close", (status) => {
      let json = null;
      try {
        json = JSON.parse(stdout);
      } catch {}
      resolve({ status, stdout, stderr, json });
    });
  });
}

test("transition planning 401 reports no mutation and makes no writes", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-401-"));
  const methods = [];
  const server = createServer((req, res) => {
    methods.push(req.method);
    res.writeHead(401, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "unauthorized" }));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  });
  const env = makeEnv(dir, { JIRA_PROTOCOL_TEST_MODE: "1", JIRA_BASE_URL: `http://127.0.0.1:${server.address().port}`, JIRA_SESSION_COOKIE: "fixture" });
  for (const args of [
    ["transition", "--op-id", "one", "--issue", "LEL-1", "--transition-id", "1", "--target-column", "2"],
    ["transition-to-status", "--op-id", "two", "--issue", "LEL-1", "--status", "2"],
  ]) {
    const result = await runCliAsync(args, env);
    assert.equal(result.status, 1);
    assert.equal(result.json.error.httpStatus, 401);
    assert.equal(result.json.error.phase, "planning");
    assert.equal(result.json.error.mutation, "not_attempted");
  }
  assert.ok(methods.length > 0);
  assert.ok(methods.every((method) => method === "GET"));
});

test("root help, command help, and workflows work offline with authoritative schema", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-help-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = makeEnv(dir);

  const rootText = runCli(["--help"], env);
  assert.equal(rootText.status, 0);
  assert.match(rootText.stdout, /Workflows/);
  assert.match(rootText.stdout, /Exit codes:/);

  const rootJson = runCli(["--help", "--json"], env);
  assert.equal(rootJson.status, 0);
  assert.equal(rootJson.json.usage, "t-jira <command> [options] [--json]");
  assert.ok(
    Array.isArray(rootJson.json.workflows) &&
      rootJson.json.workflows.length >= 4
  );
  assert.ok(rootJson.json.exit_codes["2"]);
  const sub = rootJson.json.commands["create-subtask"];
  assert.deepEqual(sub.required_options, ["op-id", "parent"]);
  assert.ok(sub.optional_options.includes("issue-type-id"));
  assert.ok(sub.optional_options.includes("fields"));
  assert.ok(sub.optional_options.includes("allow-duplicate"));
  assert.equal(sub.options["allow-duplicate"].repeatable, true);
  assert.ok(!Object.hasOwn(sub.options, "journal"));
  assert.ok(!Object.hasOwn(sub.options, "resolve-unknown"));

  const wf = runCli(["workflows"], env);
  assert.equal(wf.status, 0);
  assert.equal(wf.json.ok, true);
  assert.equal(wf.json.command, "workflows");
  assert.ok(wf.json.workflows.some((w) => w.name === "interruption-recovery"));

  const cmdHelp = runCli(["search", "--help", "--json"], env);
  assert.equal(cmdHelp.status, 0);
  assert.deepEqual(Object.keys(cmdHelp.json.commands), ["search"]);
  assert.deepEqual(cmdHelp.json.commands.search.options.instance.enum, [
    "jira3",
  ]);
});

test("all public commands fail closed with INVALID_REQUEST exit 2 and command help before JiraTransport", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-val-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = makeEnv(dir, {
    JIRA_BASE_URL: "https://invalid.example.invalid",
  });

  const badJsonFile = join(dir, "bad.json");
  writeFileSync(badJsonFile, "{not-json");
  const badBatchFile = join(dir, "empty-batch.json");
  writeFileSync(badBatchFile, "[]");
  const badFragFile = join(dir, "bad-frag.json");
  writeFileSync(
    badFragFile,
    JSON.stringify([{ type: "text", text: "https://forbidden.example" }])
  );

  const cases = [
    ["extract", ["extract", "--issue", "LEL-1", "--page-size", "0"]],
    ["siblings", ["siblings", "--issue", "LEL-1"]],
    [
      "read-fields",
      ["read-fields", "--issue", "LEL-1", "--fields", "unknown_field"],
    ],
    [
      "search",
      ["search", "--instance", "jira2", "--project", "LEL", "--terms", '["a"]'],
    ],
    [
      "search",
      [
        "search",
        "--instance",
        "jira3",
        "--project",
        "LEL",
        "--terms",
        '["a"]',
        "--page-size",
        "101",
      ],
    ],
    ["read-chunk", ["read-chunk", "--id", "not-a-uuid", "--offset", "0"]],
    [
      "read-chunk",
      [
        "read-chunk",
        "--id",
        "11111111-1111-4111-8111-111111111111",
        "--offset",
        "-1",
      ],
    ],
    [
      "comment",
      [
        "comment",
        "--op-id",
        "c1",
        "--issue",
        "LEL-1",
        "--fragments",
        join(dir, "missing.json"),
      ],
    ],
    [
      "comment",
      [
        "comment",
        "--op-id",
        "c2",
        "--issue",
        "LEL-1",
        "--fragments",
        badFragFile,
      ],
    ],
    [
      "create-backlog-issue",
      ["create-backlog-issue", "--op-id", "e1", "--summary", "   "],
    ],
    [
      "create-backlog-issue",
      [
        "create-backlog-issue",
        "--op-id",
        "e2",
        "--summary",
        "Ok",
        "--fields",
        "[]",
      ],
    ],
    [
      "create-subtask",
      ["create-subtask", "--op-id", "s1", "--parent", "LEL-1"],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s2",
        "--parent",
        "LEL-1",
        "--summary",
        "x",
        "--allow-duplicate",
        "x",
      ],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s3",
        "--parent",
        "LEL-1",
        "--file",
        badBatchFile,
      ],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s4",
        "--parent",
        "LEL-1",
        "--summary",
        "x",
        "--issue-type-id",
        "0",
      ],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s5",
        "--parent",
        "LEL-1",
        "--summary",
        "x",
        "--fields",
        '{"parent":"LEL-2"}',
      ],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s6",
        "--parent",
        "LEL-1",
        "--file",
        badJsonFile,
        "--fields",
        '{"a":"b"}',
      ],
    ],
    [
      "create-subtask",
      [
        "create-subtask",
        "--op-id",
        "s7",
        "--parent",
        "LEL-1",
        "--summary",
        "x",
        "--journal",
        badJsonFile,
      ],
    ],
    [
      "transition-to-status",
      [
        "transition-to-status",
        "--op-id",
        "t1",
        "--issue",
        "LEL-1",
        "--status",
        "Done",
        "--via",
        "4",
      ],
    ],
    [
      "transition-to-status",
      [
        "transition-to-status",
        "--op-id",
        "t2",
        "--issue",
        "LEL-1",
        "--status",
        "5",
        "--via",
        "4,0",
      ],
    ],
    [
      "transition",
      [
        "transition",
        "--op-id",
        "t3",
        "--issue",
        "LEL-1",
        "--transition-id",
        "abc",
        "--target-column",
        "2",
      ],
    ],
    [
      "assign",
      [
        "assign",
        "--op-id",
        "a1",
        "--issue",
        "LEL-1",
        "--assignee",
        "bad login",
      ],
    ],
    [
      "flag",
      [
        "flag",
        "--op-id",
        "f1",
        "--issue",
        "LEL-1",
        "--action",
        "toggle",
        "--comment",
        "x",
      ],
    ],
    ["confirm", ["confirm", "--op-id", "cf1", "--digest", "   "]],
    ["status", ["status", "--op-id", "../bad"]],
    ["resume", ["resume", "--op-id", "bad id"]],
    ["transition", ["transition", "--bad-flag", "1"]],
  ];

  for (const [expectedCmd, argv] of cases) {
    const res = runCli(argv, env);
    assert.equal(
      res.status,
      2,
      `expected exit 2 for ${argv.join(" ")}, got ${res.status}: ${res.stdout}`
    );
    assert.equal(res.json?.error?.code, "INVALID_REQUEST", argv.join(" "));
    assert.deepEqual(
      res.json?.next_actions,
      [{ kind: "help", argv: [expectedCmd, "--help", "--json"] }],
      argv.join(" ")
    );
  }
});

test("generic offline validate supports any command and preserves legacy read-fields output", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-gval-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = makeEnv(dir);

  const legacy = runCli(
    ["validate", "--issue", "LEL-9", "--fields", "summary,flagged"],
    env
  );
  assert.equal(legacy.status, 0);
  assert.deepEqual(legacy.json, {
    ok: true,
    command: "read-fields",
    issue: "LEL-9",
    fields: ["summary", "flagged"],
    next_actions: [],
  });

  const batchFile = join(dir, "batch.json");
  writeFileSync(
    batchFile,
    JSON.stringify([
      { summary: "Item 1" },
      { summary: "Item 2", fields: { customfield_10481: "SERVICE" } },
    ])
  );
  const batchVal = runCli(
    [
      "validate",
      "--target-command",
      "create-subtask",
      "--op-id",
      "op-batch",
      "--parent",
      "LEL-1",
      "--file",
      batchFile,
      "--issue-type-id",
      "10101",
      "--allow-duplicate",
      "Item 1",
    ],
    env
  );
  assert.equal(batchVal.status, 0, batchVal.stdout);
  assert.equal(batchVal.json.valid, true);
  assert.equal(batchVal.json.command, "create-subtask");
  assert.equal(batchVal.json.normalized.mode, "batch");
  assert.equal(batchVal.json.normalized.itemCount, 2);

  const extraLegacyOpt = runCli(
    [
      "validate",
      "--target-command",
      "create-subtask",
      "--op-id",
      "op-single",
      "--parent",
      "LEL-1",
      "--summary",
      "Example",
      "--issue",
      "LEL-2",
    ],
    env
  );
  assert.equal(extraLegacyOpt.status, 2);
  assert.deepEqual(extraLegacyOpt.json.next_actions, [
    { kind: "help", argv: ["create-subtask", "--help", "--json"] },
  ]);

  const badTargetOpt = runCli(
    ["validate", "--target-command", "assign", "--bogus", "1"],
    env
  );
  assert.equal(badTargetOpt.status, 2);
  assert.equal(badTargetOpt.json.error.code, "INVALID_REQUEST");
  assert.deepEqual(badTargetOpt.json.next_actions, [
    { kind: "help", argv: ["assign", "--help", "--json"] },
  ]);

  const selfTarget = runCli(["validate", "--target-command", "validate"], env);
  assert.equal(selfTarget.status, 2);
  assert.equal(selfTarget.json.error.code, "INVALID_REQUEST");
});

test("missing chunk/operation IDs classify distinctly from malformed requests", (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-missing-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = makeEnv(dir);

  const missingOp = runCli(["status", "--op-id", "missing-op"], env);
  assert.equal(missingOp.status, 1);
  assert.equal(missingOp.json.error.code, "OPERATION_NOT_FOUND");

  const missingChunkId = "11111111-1111-4111-8111-111111111111";
  const missingChunk = runCli(
    ["read-chunk", "--id", missingChunkId, "--offset", "0"],
    env
  );
  assert.equal(missingChunk.status, 1);
  assert.equal(missingChunk.json.error.code, "CHUNK_NOT_FOUND");
});

test("read-chunk UTF-8 offset error classifies as INVALID_REQUEST exit 2 after chunk file exists", async (t) => {
  const { mkdir, writeFile } = await import("node:fs/promises");
  const dir = mkdtempSync(join(tmpdir(), "t-jira-chunk-off-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const env = makeEnv(dir);
  const chunkId = "22222222-2222-4222-8222-222222222222";
  await mkdir(join(dir, "chunks"), { recursive: true });
  await writeFile(
    join(dir, "chunks", `${chunkId}.json`),
    Buffer.from('{"a":"я"}', "utf8")
  );

  const badOffset = runCli(
    ["read-chunk", "--id", chunkId, "--offset", "7"],
    env
  );
  assert.equal(badOffset.status, 2);
  assert.equal(badOffset.json.error.code, "INVALID_REQUEST");
  assert.deepEqual(badOffset.json.next_actions, [
    { kind: "help", argv: ["read-chunk", "--help", "--json"] },
  ]);
});

test("create-subtask --issue-type-id, --fields, --allow-duplicate, MissingRequiredFields, Stale, Unknown, and redacted JSONL", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "t-jira-loop-"));
  let requireTeam = true;
  let transitionName = "Start";
  let dropNextPut = false;
  let nextKey = 200;
  const created = new Map();
  const existingChildren = [
    { key: "LEL-150", fields: { summary: "Existing Child" } },
  ];

  const server = createServer((req, res) => {
    if (req.method === "PUT" && req.url.includes("transitionAndRank")) {
      if (dropNextPut) {
        dropNextPut = false;
        req.socket.destroy();
        return;
      }
      res.writeHead(200, { "content-type": "application/json" });
      res.end("{}");
      return;
    }
    if (req.method === "POST" && req.url === "/rest/api/2/issue") {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        const fields = JSON.parse(body).fields;
        nextKey += 1;
        const key = `LEL-${nextKey}`;
        created.set(key, fields);
        res.writeHead(201, { "content-type": "application/json" });
        res.end(JSON.stringify({ key, id: String(nextKey) }));
      });
      return;
    }
    let payload;
    if (req.url.includes("/createmeta")) {
      payload = {
        projects: [
          {
            key: "LEL",
            id: "10848",
            issuetypes: [
              {
                id: "10101",
                name: "Sub-task",
                subtask: true,
                fields: {
                  summary: { name: "Summary", required: true },
                  customfield_10481: { name: "Team", required: requireTeam },
                },
              },
              {
                id: "10102",
                name: "QA Sub-task",
                subtask: true,
                fields: {
                  summary: { name: "Summary", required: true },
                  customfield_10481: { name: "Team", required: requireTeam },
                },
              },
            ],
          },
        ],
      };
    } else if (req.url.startsWith("/rest/api/2/issue/LEL-1?")) {
      payload = {
        key: "LEL-1",
        id: "1",
        fields: {
          project: { id: "10848", key: "LEL" },
          issuetype: { id: "10100", name: "Task" },
          status: { id: "1" },
          subtasks: existingChildren,
        },
      };
    } else if (req.url.includes("details.json")) {
      payload = { key: "LEL-1", id: 1 };
    } else if (req.url.includes("transitions.json")) {
      payload = {
        transitions: [
          {
            id: 1,
            name: transitionName,
            targetStatus: "4",
            hasTransitionView: false,
          },
        ],
      };
    } else if (req.url.includes("allData.json")) {
      payload = {
        rapidViewId: 298290,
        columnsData: { columns: [{ id: 2, name: "Active", statusIds: ["4"] }] },
        issuesData: { issues: [] },
      };
    } else {
      const m = /^\/rest\/api\/2\/issue\/(LEL-\d+)/.exec(req.url);
      const saved = m ? created.get(m[1]) : null;
      payload = {
        key: m[1],
        id: m[1].slice(4),
        fields: saved
          ? {
              project: { id: "10848", key: "LEL" },
              issuetype: saved.issuetype,
              parent: saved.parent,
              summary: saved.summary,
              customfield_10481: saved.customfield_10481,
            }
          : { status: { id: "4" } },
      };
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify(payload));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  });

  const secretCookie = "secret-cookie-value-999";
  const env = makeEnv(dir, {
    JIRA_PROTOCOL_TEST_MODE: "1",
    JIRA_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    JIRA_SESSION_COOKIE: secretCookie,
  });

  // 1. MissingRequiredFields returns nonzero exit 1 and logs MISSING_REQUIRED_FIELDS
  const missingReq = await runCliAsync(
    [
      "create-subtask",
      "--op-id",
      "sub-miss",
      "--parent",
      "LEL-1",
      "--issue-type-id",
      "10102",
      "--summary",
      "Needs team",
    ],
    env
  );
  assert.equal(missingReq.status, 1);
  assert.equal(missingReq.json.state, "MissingRequiredFields");

  // 2. Single subtask with --issue-type-id and --fields completes and verifies readback
  const secretFieldVal = "SECRET_TEAM_TOKEN_VALUE";
  const subPlan = await runCliAsync(
    [
      "create-subtask",
      "--op-id",
      "sub-ok",
      "--parent",
      "LEL-1",
      "--issue-type-id",
      "10102",
      "--summary",
      "Sensitive Summary Text",
      "--fields",
      JSON.stringify({ customfield_10481: secretFieldVal }),
    ],
    env
  );
  assert.equal(subPlan.status, 0);
  assert.equal(subPlan.json.state, "AwaitingConfirmation");
  assert.equal(subPlan.json.operation.issueTypeId, "10102");

  const subConfirm = await runCliAsync(
    ["confirm", "--op-id", "sub-ok", "--digest", subPlan.json.confirmation],
    env
  );
  assert.equal(subConfirm.status, 0);
  assert.equal(subConfirm.json.state, "Completed");
  assert.equal(subConfirm.json.readback.issueTypeId, "10102");
  assert.equal(
    subConfirm.json.readback.persistedFields.customfield_10481.matched,
    true
  );

  // 3. Batch subtask with --issue-type-id and --allow-duplicate
  requireTeam = false;
  const batchPath = join(dir, "subtasks.json");
  writeFileSync(batchPath, JSON.stringify([{ summary: "Existing Child" }]));
  const batchPlan = await runCliAsync(
    [
      "create-subtask",
      "--op-id",
      "sub-batch",
      "--parent",
      "LEL-1",
      "--file",
      batchPath,
      "--issue-type-id",
      "10101",
      "--allow-duplicate",
      "Existing Child",
    ],
    env
  );
  assert.equal(batchPlan.status, 0);
  assert.equal(batchPlan.json.state, "AwaitingConfirmation");
  assert.equal(batchPlan.json.items[0].match, "duplicate-allowed");

  const batchConfirm = await runCliAsync(
    [
      "confirm",
      "--op-id",
      "sub-batch",
      "--digest",
      batchPlan.json.confirmation,
    ],
    env
  );
  assert.equal(batchConfirm.status, 0);
  assert.equal(batchConfirm.json.state, "Completed");

  // 4. Stale transition state exits 1 and logs OPERATION_STALE
  const stalePlan = await runCliAsync(
    [
      "transition",
      "--op-id",
      "tr-stale",
      "--issue",
      "LEL-1",
      "--transition-id",
      "1",
      "--target-column",
      "2",
    ],
    env
  );
  assert.equal(stalePlan.status, 0);
  transitionName = "Renamed";
  const staleConfirm = await runCliAsync(
    ["confirm", "--op-id", "tr-stale", "--digest", stalePlan.json.confirmation],
    env
  );
  assert.equal(staleConfirm.status, 1);
  assert.equal(staleConfirm.json.state, "Stale");
  const staleStatus = await runCliAsync(["status", "--op-id", "tr-stale"], env);
  assert.equal(staleStatus.status, 1);
  assert.equal(staleStatus.json.state, "Stale");

  // 5. Unknown transition state exits 1 and logs OPERATION_UNKNOWN
  const unkPlan = await runCliAsync(
    [
      "transition",
      "--op-id",
      "tr-unk",
      "--issue",
      "LEL-1",
      "--transition-id",
      "1",
      "--target-column",
      "2",
    ],
    env
  );
  assert.equal(unkPlan.status, 0);
  dropNextPut = true;
  const unkConfirm = await runCliAsync(
    ["confirm", "--op-id", "tr-unk", "--digest", unkPlan.json.confirmation],
    env
  );
  assert.equal(unkConfirm.status, 1);
  assert.equal(unkConfirm.json.state, "Unknown");

  // 6. Verify JSONL log redaction, separate reason + stable code, and no bodies/paths/values
  const logRaw = readFileSync(env.T_JIRA_LOG_FILE, "utf8");
  assert.ok(!logRaw.includes(secretCookie));
  assert.ok(!logRaw.includes(secretFieldVal));
  assert.ok(!logRaw.includes("Sensitive Summary Text"));
  assert.ok(!logRaw.includes(batchPath));
  assert.ok(!logRaw.includes(dir));
  const entries = logRaw
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line));
  assert.ok(
    entries.some(
      (e) =>
        e.op_id === "sub-miss" &&
        e.error_code === "MISSING_REQUIRED_FIELDS" &&
        e.error_reason.includes("customfield_10481")
    )
  );
  assert.ok(
    entries.some(
      (e) =>
        e.op_id === "tr-stale" &&
        e.error_code === "OPERATION_STALE" &&
        typeof e.error_reason === "string" &&
        e.error_reason.length > 0
    )
  );
  assert.ok(
    entries.some(
      (e) =>
        e.op_id === "tr-unk" &&
        e.error_code === "OPERATION_UNKNOWN" &&
        typeof e.error_reason === "string" &&
        e.error_reason.length > 0
    )
  );
});
