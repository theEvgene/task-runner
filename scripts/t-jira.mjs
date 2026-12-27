#!/usr/bin/env node
import { spawnSync } from "node:child_process";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { extractIssue } from "./jira_protocol/extract.mjs";
import { jiraSessionOptions, JiraSessionError } from "./t-jira-session.mjs";
import {
  ManagedAuthError,
  authErrorFields,
  managedAuthActions,
  managedWriteReceipt,
} from "./t-jira-auth-core.mjs";
import { withNativeOperation } from "./t-jira-auth-pipe.mjs";
import { managedManager } from "./t-jira-auth-local.mjs";
import { managedTransport } from "./t-jira-auth-auto.mjs";
import { JiraTransport, redactSecrets } from "./jira_protocol/protocol.mjs";
import { readCompactFields } from "./jira_protocol/read-fields.mjs";
import { searchIssues } from "./jira_protocol/search.mjs";
import { createReadExecutor } from "./jira_protocol/spirit-read.mjs";
import { findSiblingIssues } from "./jira_protocol/siblings.mjs";
import { discoverEditMeta } from "./jira_protocol/operations-edit.mjs";
import { readChunk, saveLargeResult } from "./t-jira-chunks.mjs";
import {
  REGISTRY,
  WORKFLOWS,
  validateCommandRequest,
} from "./t-jira-registry.mjs";
import { operationStore, validateOpId } from "./t-jira-store.mjs";
import {
  effectiveMode,
  loadBridgeRuntime,
  parseTransportFlags,
  transportError,
} from "./t-jira-bridge.mjs";
import { buildHelp, formatHumanHelp } from "./t-jira-help.mjs";
import { parse, summarizeValidated } from "./t-jira-cli-parse.mjs";
import { recordTimingEvent } from "./t_jira/timings.mjs";
import { classifyStateOutcome, sanitizeLogReason } from "./t-jira-outcome.mjs";
import {
  LOCAL_DIAGNOSTIC_COMMANDS,
  runLocalDiagnostic,
} from "./t-jira-cli-diagnostics.mjs";

async function makeTransport(readOnly = false) {
  if (process.env.T_JIRA_HTTP_AUTH === "managed")
    return managedTransport(managedManager(), readOnly);
  return new JiraTransport(jiraSessionOptions());
}

function runRead(read) {
  const run = async () => read(await createReadExecutor(() => makeTransport(true)));
  return process.env.T_JIRA_HTTP_AUTH === "managed" ? withNativeOperation(run) : run();
}

function emit(value) {
  console.log(JSON.stringify(redactSecrets(value)));
}

let requestValidated = false;
const parseState = { command: undefined, helpCommand: undefined };
const started = Date.now();
const rawArgs = process.argv.slice(2);
if (rawArgs[0] === "routing") {
  const routingGuardPath = join(
    dirname(fileURLToPath(import.meta.url)),
    "routing_guard.py"
  );
  const python = process.env.PYTHON || "python";
  const proc = spawnSync(python, [routingGuardPath, ...rawArgs.slice(1)], {
    stdio: "inherit",
  });
  if (proc.error) {
    console.error(JSON.stringify({ error: proc.error.message }));
    process.exit(1);
  }
  process.exit(proc.status ?? 1);
}
let activeMode = "lenovo-local";
let loggedCommand = null;
let loggedJobId = null;
let errorCode = null;
let errorReason = null;
let loggedState = null;
let skipLog = rawArgs[0] === "recover-session";

try {
  const transport = parseTransportFlags(rawArgs);
  activeMode = effectiveMode(transport.mode);
  if (transport.jobId && activeMode !== "bridge")
    throw transportError(
      "invalid_transport_flag",
      "--job-id requires --mode bridge"
    );
  const { command, options } = parse([...transport.args], parseState);
  loggedCommand = command ?? null;
  if (command === "recover-session") skipLog = true;
  if (options.help || !command) {
    if (!command && !options.help) throw new Error("Command required");
    skipLog = true;
    const h = buildHelp(command);
    if (options.json) console.log(JSON.stringify(h));
    else console.log(formatHumanHelp(h));
  } else {
    const validated = await validateCommandRequest(command, options);
    if (
      activeMode === "bridge" &&
      ["auth-login", "auth-close"].includes(command) &&
      !(command === "auth-login" && options["confirm-legacy-pause"] === true)
    )
      throw transportError(
        "JIRA_AUTH_LOCAL_ONLY",
        "Authentication changes require the Lenovo operator",
        {
          nextActions: [
            { kind: "operator", argv: [command, "--mode", "lenovo-local"] },
          ],
        }
      );
    const relay =
      activeMode === "bridge" &&
      !LOCAL_DIAGNOSTIC_COMMANDS.has(command) &&
      !["workflows", "validate"].includes(command);
    let bridgeCfg = null;
    let bridge = null;
    if (relay) {
      bridge = await loadBridgeRuntime();
      bridgeCfg = bridge.loadBridgeConfig();
      const chunkDir = bridge.dellChunkDir(bridgeCfg);
      if (chunkDir && !process.env.T_JIRA_CHUNK_DIR)
        process.env.T_JIRA_CHUNK_DIR = chunkDir;
    }
    if (relay && bridgeCfg && command !== "read-chunk") {
      requestValidated = true;
      const routed = await bridge.routeBridgeCommand({
        command,
        options,
        args: transport.args,
        jobId: transport.jobId,
        cfg: bridgeCfg,
      });
      emit(routed.body);
      loggedState = routed.state;
      loggedJobId = routed.body?.job_id ?? null;
      if (routed.exitCode) {
        process.exitCode = routed.exitCode;
        errorCode = routed.errorCode;
        errorReason = routed.errorReason;
      }
    } else if (["auth-login", "auth-check", "auth-close"].includes(command)) {
      requestValidated = true;
      if (process.env.T_JIRA_HTTP_AUTH !== "managed")
        throw new ManagedAuthError(
          "JIRA_AUTH_CONFIG",
          "Explicit managed HTTP mode is required"
        );
      const manager = managedManager();
      const action = {
        "auth-login": "login",
        "auth-check": "check",
        "auth-close": "close",
      }[command];
      const receipt =
        command === "auth-login"
          ? await manager.login({
              confirmLegacyPause: options["confirm-legacy-pause"] === true,
            })
          : await manager[action]();
      loggedState = receipt.outcome;
      emit(receipt);
    } else if (LOCAL_DIAGNOSTIC_COMMANDS.has(command)) {
      requestValidated = true;
      const d = await runLocalDiagnostic(
        command,
        activeMode,
        validated,
        transport.jobId,
        emit
      );
      loggedState = d.state;
      loggedJobId = d.jobId;
      if (d.exitCode) {
        process.exitCode = d.exitCode;
        errorCode = d.errorCode;
        errorReason = d.errorReason;
      }
    } else if (command === "read-chunk") {
      requestValidated = true;
      const chunkDir =
        process.env.T_JIRA_CHUNK_DIR ?? join(homedir(), ".t-jira", "chunks");
      const result = await readChunk(chunkDir, validated.id, validated.offset);
      emit(result);
    } else if (command === "workflows") {
      requestValidated = true;
      emit({ ok: true, command: "workflows", workflows: WORKFLOWS });
    } else if (command === "validate") {
      requestValidated = true;
      if (validated.legacyReadFields) {
        emit({
          ok: true,
          command: "read-fields",
          issue: validated.normalized.issue,
          fields: validated.normalized.fields,
          next_actions: [],
        });
      } else {
        const summary = summarizeValidated(
          validated.targetCommand,
          validated.normalized
        );
        emit({
          ok: true,
          command: validated.targetCommand,
          valid: true,
          ...(validated.targetCommand === "read-fields"
            ? { issue: summary.issueKey, fields: summary.fields }
            : {}),
          normalized: summary,
          next_actions: [],
        });
      }
    } else {
      requestValidated = true;
      let result;
      if (
        [
          "comment",
          "create-backlog-issue",
          "create-subtask",
          "ensure",
          "transition",
          "transition-to-status",
          "assign",
          "flag",
          "edit",
          "confirm",
          "status",
          "resume",
        ].includes(command)
      ) {
        const store = operationStore(
          process.env.T_JIRA_STATE_DIR ??
            join(homedir(), ".t-jira", "operations")
        );
        if (command === "comment") {
          result = await store.planComment(validated.opId, {
            issueKey: validated.issueKey,
            fragments: validated.fragments,
          });
        } else if (command === "status") {
          result = await store.status(validated.opId);
        } else if (command === "resume") {
          result = await store.resume(validated.opId, () =>
            makeTransport(true)
          );
        } else {
          const transport = await makeTransport();
          if (command === "create-subtask") {
            result =
              validated.mode === "batch"
                ? await store.planBatch(validated.opId, transport, {
                    parent: validated.parent,
                    items: validated.items,
                    ...(validated.issueTypeId !== undefined
                      ? { issueTypeId: validated.issueTypeId }
                      : {}),
                    ...(validated.allowDuplicates !== undefined
                      ? { allowDuplicates: validated.allowDuplicates }
                      : {}),
                  })
                : await store.planSubtask(validated.opId, transport, {
                    parent: validated.parent,
                    summary: validated.summary,
                    ...(validated.description !== undefined
                      ? { description: validated.description }
                      : {}),
                    ...(validated.issueTypeId !== undefined
                      ? { issueTypeId: validated.issueTypeId }
                      : {}),
                    ...(validated.fields !== undefined
                      ? { fields: validated.fields }
                      : {}),
                  });
          } else if (command === "create-backlog-issue") {
            result = await store.planBacklogIssue(validated.opId, transport, {
              summary: validated.summary,
              ...(validated.description !== undefined
                ? { description: validated.description }
                : {}),
              fields: validated.fields,
            });
          } else if (command === "ensure") {
            result = await store.planEnsure(validated.opId, transport, {
              issueKey: validated.issueKey,
              ...(validated.assignee !== undefined
                ? { assignee: validated.assignee }
                : {}),
              ...(validated.status !== undefined
                ? { status: validated.status }
                : {}),
            });
          } else if (command === "transition-to-status") {
            result = await store.planTarget(validated.opId, transport, {
              issueKey: validated.issueKey,
              status: validated.status,
              ...(validated.via !== undefined ? { via: validated.via } : {}),
            });
          } else if (command === "transition") {
            result = await store.plan(validated.opId, transport, {
              issueKey: validated.issueKey,
              transitionId: validated.transitionId,
              targetColumn: validated.targetColumn,
            });
          } else if (command === "assign") {
            result = await store.planWrite(
              validated.opId,
              transport,
              "assign",
              { issueKey: validated.issueKey, assignee: validated.assignee }
            );
          } else if (command === "flag") {
            result = await store.planWrite(validated.opId, transport, "flag", {
              issueKey: validated.issueKey,
              action: validated.action,
              comment: validated.comment,
            });
          } else if (command === "edit") {
            result = await store.planEdit(validated.opId, transport, {
              issueKey: validated.issueKey,
              expectedHash: validated.expectedHash,
              ...(validated.description !== undefined
                ? { description: validated.description }
                : {}),
              ...(validated.clearChecklist !== undefined
                ? { clearChecklist: validated.clearChecklist }
                : {}),
            });
          } else {
            result = await store.confirm(
              validated.opId,
              validated.digest,
              transport
            );
            result = managedWriteReceipt(result, transport, validated.opId);
          }
          if (transport.authRequired && command !== "confirm")
            throw new ManagedAuthError();
        }
        emit(result);
      } else if (command === "extract" || command === "siblings") {
        const transport = await makeTransport(true);
        result =
          command === "extract"
            ? await extractIssue(transport, validated.issueKey, {
                pageSize: validated.pageSize,
                maxPages: validated.maxPages,
              })
            : await findSiblingIssues(transport, {
                issueKey: validated.issueKey,
                assignee: validated.assignee,
              });
        if (transport.authRequired) throw new ManagedAuthError();
        emit(
          command === "extract"
            ? await saveLargeResult(
                process.env.T_JIRA_CHUNK_DIR ??
                  join(homedir(), ".t-jira", "chunks"),
                result
              )
            : result
        );
      } else if (command === "search") {
        result = await runRead((transport) => searchIssues(transport, validated));
        emit(
          await saveLargeResult(
            process.env.T_JIRA_CHUNK_DIR ??
              join(homedir(), ".t-jira", "chunks"),
            result
          )
        );
      } else if (command === "read-fields") {
        result = await runRead((transport) =>
          readCompactFields(transport, {
            issueKey: validated.issueKey,
            fields: validated.fields.join(","),
          })
        );
        emit(result);
      } else if (command === "edit-meta") {
        const transport = await makeTransport(true);
        result = await discoverEditMeta(transport, {
          issueKey: validated.issueKey,
          reportFields: validated.reportFields,
          checklistFields: validated.checklistFields,
        });
        emit(result);
      }
      const outcome = classifyStateOutcome(command, result);
      loggedState = outcome.state;
      if (outcome.exitCode !== 0) {
        process.exitCode = outcome.exitCode;
        errorCode = outcome.errorCode;
        errorReason = outcome.errorReason;
      }
    }
  }
} catch (error) {
  const cmd = parseState.command;
  const missingOperation =
    error.code === "ENOENT" && ["confirm", "status", "resume"].includes(cmd);
  const missingChunk = error.code === "ENOENT" && cmd === "read-chunk";
  const badChunkOffset =
    cmd === "read-chunk" && error.message === "Invalid UTF-8 offset";
  let code;
  let exitCode;
  let next_actions = [];
  let message = redactSecrets(error.message ?? "Unexpected error");
  let bridgeDetails = null;
  let bridgeHint = null;

  if (error?.bridge === true) {
    code = error.code;
    exitCode = error.exitCode;
    message = redactSecrets(error.message);
    next_actions = error.nextActions ?? [];
    bridgeDetails = error.details ?? null;
    bridgeHint = error.hint ?? null;
  } else if (error instanceof JiraSessionError) {
    code = error.code;
    exitCode = 1;
    bridgeHint = error.hint;
    if (error instanceof ManagedAuthError) {
      let opId;
      try {
        opId = validateOpId(rawArgs[rawArgs.indexOf("--op-id") + 1]);
      } catch {}
      next_actions = managedAuthActions(
        error,
        ["confirm", "resume"].includes(cmd) ? opId : null
      );
    }
  } else if (missingOperation) {
    code = "OPERATION_NOT_FOUND";
    exitCode = 1;
    message = "Operation plan was not found";
  } else if (missingChunk) {
    code = "CHUNK_NOT_FOUND";
    exitCode = 1;
    message = "Stored result chunk was not found";
  } else if (!requestValidated || badChunkOffset) {
    code = "INVALID_REQUEST";
    exitCode = 2;
    const helpTarget = parseState.helpCommand ?? cmd;
    next_actions = [
      {
        kind: "help",
        argv: [...(helpTarget ? [helpTarget] : []), "--help", "--json"],
      },
    ];
  } else {
    code = "RUNTIME_ERROR";
    exitCode = 1;
  }

  errorCode = code;
  errorReason = sanitizeLogReason(message) ?? code;
  emit({
    ok: false,
    ...(error?.bridge === true ? { mode: "bridge" } : {}),
    error: {
      code,
      message,
      ...authErrorFields(error),
      ...(bridgeDetails ? { details: bridgeDetails } : {}),
      ...((["transition", "transition-to-status", "ensure"].includes(cmd) ||
        (error instanceof JiraSessionError &&
          [
            "create-subtask",
            "create-backlog-issue",
            "comment",
            "ensure",
            "assign",
            "flag",
            "edit",
          ].includes(cmd))) &&
      requestValidated
        ? { phase: "planning", mutation: "not_attempted" }
        : {}),
    },
    ...(bridgeHint ? { hint: bridgeHint } : {}),
    next_actions,
  });
  process.exitCode = exitCode;
} finally {
  if (!skipLog && parseState.command !== "recover-session")
    try {
      const known = new Set([
        "help",
        "json",
        ...Object.values(REGISTRY).flatMap((spec) => Object.keys(spec.options)),
      ]);
      const names = [];
      for (let i = 0; i < rawArgs.length; i += 1) {
        const arg = rawArgs[i];
        if (!arg.startsWith("--")) continue;
        const key = arg.slice(2);
        if (known.has(key)) names.push(key);
      }
      const opIndex = rawArgs.indexOf("--op-id");
      let opId = null;
      if (requestValidated && opIndex >= 0 && opIndex + 1 < rawArgs.length) {
        try {
          opId = validateOpId(rawArgs[opIndex + 1]);
        } catch {}
      }
      const exitCode = process.exitCode || 0;
      const path =
        process.env.T_JIRA_LOG_FILE ??
        join(homedir(), ".config", "task-runner", "logs", "t-jira.jsonl");
      mkdirSync(dirname(path), { recursive: true });
      appendFileSync(
        path,
        JSON.stringify({
          schema: "t-jira-log/1",
          ts: new Date().toISOString(),
          command: loggedCommand,
          mode: activeMode,
          args: names,
          op_id: opId,
          job_id: loggedJobId,
          status: exitCode ? "error" : "success",
          exit_code: exitCode,
          state: loggedState,
          error_code: exitCode ? (errorCode ?? "RUNTIME_ERROR") : null,
          error_reason: exitCode
            ? (sanitizeLogReason(errorReason) ?? "Operation did not succeed")
            : null,
          duration_ms: Date.now() - started,
        }) + "\n"
      );
      recordTimingEvent({
        op_id: opId,
        action_type: `t-jira:${loggedCommand}`,
        stage: "tool_call",
        tool: "t-jira",
        host: ["local", "lenovo-local"].includes(activeMode) ? "lenovo" : "dell",
        started_at: new Date(started).toISOString(),
        duration_ms: Date.now() - started,
        outcome: exitCode ? "error" : "ok",
        job_id: loggedJobId,
      });
    } catch {
      /* Logging must never change the operation result. */
    }
}
