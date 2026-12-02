#!/usr/bin/env node
// Explicitly invoked offline journeys; results can be compared with a prior run.
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const dir = mkdtempSync(join(tmpdir(), "t-jira-eval-"));
const cli = join(dirname(fileURLToPath(import.meta.url)), "t-jira.mjs");
const output = process.argv[2] ?? "t-jira-eval-results.json";
const baseline = process.argv[3];
const logFile = join(dir, "calls.jsonl");
const env = {
  ...process.env,
  T_JIRA_STATE_DIR: join(dir, "state"),
  T_JIRA_CHUNK_DIR: join(dir, "chunks"),
  T_JIRA_LOG_FILE: logFile,
};

function call(args, extraEnv = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...args], {
      env: { ...env, ...extraEnv },
    });
    let stdout = "";
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.on("error", reject);
    child.on("close", (exit) => {
      let json = {};
      try {
        json = JSON.parse(stdout);
      } catch {}
      resolve({ exit, json });
    });
  });
}

let server;
try {
  let status = "1";
  let transitionWrites = 0;
  let commentWrites = 0;
  let savedComment = null;
  let failNextCommentRead = false;

  server = createServer((req, res) => {
    if (req.method === "PUT" && req.url.includes("transitionAndRank")) {
      transitionWrites += 1;
      status = "4";
      req.socket.destroy();
      return;
    }
    if (req.method === "POST" && req.url.endsWith("/comment")) {
      let body = "";
      req.on("data", (chunk) => {
        body += chunk;
      });
      req.on("end", () => {
        commentWrites += 1;
        savedComment = { id: "77", body: JSON.parse(body).body };
        failNextCommentRead = true;
        res.writeHead(201, { "content-type": "application/json" });
        res.end(JSON.stringify({ id: "77" }));
      });
      return;
    }
    if (req.url.includes("/comment") && failNextCommentRead) {
      failNextCommentRead = false;
      res.writeHead(502, { "content-type": "application/json" });
      res.end("{}");
      return;
    }
    let payload;
    if (req.url.includes("details.json")) payload = { key: "LEL-1", id: 3 };
    else if (req.url.includes("transitions.json"))
      payload = {
        transitions: [
          { id: 1, name: "Start", targetStatus: "4", hasTransitionView: false },
        ],
      };
    else if (req.url.includes("allData.json"))
      payload = {
        rapidViewId: 298290,
        columnsData: { columns: [{ id: 2, name: "Active", statusIds: ["4"] }] },
        issuesData: { issues: [] },
      };
    else if (req.url.includes("/comment"))
      payload = {
        startAt: 0,
        maxResults: 100,
        total: savedComment ? 1 : 0,
        comments: savedComment ? [savedComment] : [],
      };
    else
      payload = {
        key: "LEL-1",
        fields: { status: { id: status }, summary: "Eval issue" },
      };
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify(payload));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const jiraEnv = {
    JIRA_PROTOCOL_TEST_MODE: "1",
    JIRA_BASE_URL: `http://127.0.0.1:${server.address().port}`,
    JIRA_SESSION_COOKIE: "eval-secret-cookie",
  };

  const discovery = await call(["--help", "--json"]);
  const badSubtask = await call([
    "create-subtask",
    "--parent",
    "bad",
    "--summary",
    "x",
  ]);
  const invalid = await call([
    "validate",
    "--issue",
    "bad",
    "--fields",
    "summary",
  ]);
  const valid = await call([
    "validate",
    "--issue",
    "LEL-1",
    "--fields",
    "summary",
  ]);
  const validGeneric = await call([
    "validate",
    "--target-command",
    "create-subtask",
    "--op-id",
    "eval-sub",
    "--parent",
    "LEL-1",
    "--issue-type-id",
    "10101",
    "--summary",
    "Eval",
  ]);
  const missing = await call(["status", "--op-id", "eval-missing"]);
  const missingChunk = await call([
    "read-chunk",
    "--id",
    "11111111-1111-4111-8111-111111111111",
    "--offset",
    "0",
  ]);
  const help = await call(["status", "--help", "--json"]);

  const plannedTransition = await call(
    [
      "transition",
      "--op-id",
      "eval-lost",
      "--issue",
      "LEL-1",
      "--transition-id",
      "1",
      "--target-column",
      "2",
    ],
    jiraEnv
  );
  const confirmedLost = await call(
    [
      "confirm",
      "--op-id",
      "eval-lost",
      "--digest",
      plannedTransition.json.confirmation ?? "",
    ],
    jiraEnv
  );
  const statusLost = await call(["status", "--op-id", "eval-lost"], jiraEnv);
  const resumedLost = await call(["resume", "--op-id", "eval-lost"], jiraEnv);

  const fragmentsFile = join(dir, "fragments.json");
  writeFileSync(
    fragmentsFile,
    JSON.stringify([{ type: "text", text: "Eval comment" }])
  );
  const plannedComment = await call([
    "comment",
    "--op-id",
    "eval-comment",
    "--issue",
    "LEL-1",
    "--fragments",
    fragmentsFile,
  ]);
  const confirmedComment = await call(
    [
      "confirm",
      "--op-id",
      "eval-comment",
      "--digest",
      plannedComment.json.confirmation ?? "",
    ],
    jiraEnv
  );
  const resumedComment = await call(
    ["resume", "--op-id", "eval-comment"],
    jiraEnv
  );

  const logText = readFileSync(logFile, "utf8");
  const logLines = logText
    .trim()
    .split("\n")
    .map((line) => JSON.parse(line));

  const journeys = {
    discovery: Boolean(
      discovery.json.commands?.validate &&
      discovery.json.workflows?.length &&
      discovery.json.commands?.["create-subtask"]?.options?.["issue-type-id"]
    ),
    validation_recovery:
      badSubtask.exit === 2 &&
      badSubtask.json.next_actions?.[0]?.argv?.[0] === "create-subtask" &&
      invalid.exit === 2 &&
      valid.exit === 0 &&
      valid.json.ok === true &&
      validGeneric.exit === 0 &&
      validGeneric.json.valid === true,
    operation_recovery:
      missing.exit === 1 &&
      missing.json.error?.code === "OPERATION_NOT_FOUND" &&
      missingChunk.exit === 1 &&
      missingChunk.json.error?.code === "CHUNK_NOT_FOUND" &&
      Boolean(help.json.commands?.status),
    persisted_recovery:
      plannedTransition.exit === 0 &&
      plannedTransition.json.state === "AwaitingConfirmation" &&
      confirmedLost.exit === 1 &&
      confirmedLost.json.state === "Unknown" &&
      statusLost.exit === 1 &&
      statusLost.json.state === "Unknown" &&
      resumedLost.exit === 1 &&
      resumedLost.json.observation?.targetObserved === true &&
      transitionWrites === 1 &&
      plannedComment.exit === 0 &&
      plannedComment.json.state === "AwaitingConfirmation" &&
      confirmedComment.exit === 1 &&
      confirmedComment.json.state === "Unknown" &&
      resumedComment.exit === 0 &&
      resumedComment.json.state === "Completed" &&
      commentWrites === 1 &&
      !logText.includes("eval-secret-cookie") &&
      logLines.some(
        (entry) =>
          entry.error_code === "OPERATION_UNKNOWN" &&
          typeof entry.error_reason === "string" &&
          entry.error_reason.length > 0
      ),
  };

  const calls = [
    discovery,
    badSubtask,
    invalid,
    valid,
    validGeneric,
    missing,
    missingChunk,
    help,
    plannedTransition,
    confirmedLost,
    statusLost,
    resumedLost,
    plannedComment,
    confirmedComment,
    resumedComment,
  ];
  const result = {
    schema: "t-jira-eval/1",
    journeys,
    success: Object.values(journeys).every(Boolean),
    successful_calls: calls.filter((c) => c.exit === 0).length,
    error_calls: calls.filter((c) => c.exit !== 0).length,
    extra_calls: Math.max(0, calls.length - 15),
    recovery:
      journeys.validation_recovery &&
      journeys.operation_recovery &&
      journeys.persisted_recovery,
  };
  if (baseline) {
    const previous = JSON.parse(readFileSync(baseline, "utf8"));
    result.baseline = {
      success: previous.success,
      successful_calls: previous.successful_calls,
      error_calls: previous.error_calls,
      extra_calls: previous.extra_calls,
    };
  }
  writeFileSync(output, JSON.stringify(result, null, 2) + "\n");
  console.log(JSON.stringify(result));
  if (!result.success) process.exitCode = 1;
} finally {
  if (server) {
    server.closeAllConnections?.();
    await new Promise((resolve) => server.close(resolve));
  }
  rmSync(dir, { recursive: true, force: true });
}
