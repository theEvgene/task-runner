#!/usr/bin/env node
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { extractIssue } from "./jira_protocol/extract.mjs";
import { CONTRACT } from "./jira_protocol/operations.mjs";
import { JiraTransport, redactSecrets } from "./jira_protocol/protocol.mjs";
import { readCompactFields } from "./jira_protocol/read-fields.mjs";
import { searchIssues } from "./jira_protocol/search.mjs";
import { findSiblingIssues } from "./jira_protocol/siblings.mjs";
import { readChunk, saveLargeResult } from "./t-jira-chunks.mjs";
import {
  EXIT_CODES,
  REGISTRY,
  WORKFLOWS,
  validateCommandRequest,
} from "./t-jira-registry.mjs";
import { operationStore, validateOpId } from "./t-jira-store.mjs";

function buildHelp(command) {
  if (command) {
    const spec = REGISTRY[command];
    const args = Object.entries(spec.options)
      .map(([k, s]) => (s.required ? `--${k} <value>` : `[--${k} <value>]`))
      .join(" ");
    return {
      usage: `t-jira ${command}${args ? ` ${args}` : ""} [--json]`,
      instructions:
        "Validate offline via `validate --target-command <cmd> ...`. Plan writes with --op-id, then confirm once via `confirm`. On Unknown/Stale, run `status` then `resume`.",
      exit_codes: EXIT_CODES,
      commands: { [command]: spec },
      workflows: WORKFLOWS.filter((w) => spec.workflows.includes(w.name)),
    };
  }
  return {
    usage: "t-jira <command> [options] [--json]",
    instructions: [
      "Lenovo-local Jira CLI. Credentials stay local; help, workflows, and validate run offline without auth.",
      "1. Discover: `--help --json`, `<command> --help --json`, and `workflows`.",
      "2. Validate offline: `validate --target-command <cmd> ...` (or `validate --issue LEL-1 --fields summary`).",
      "3. Two-phase writes: plan with `--op-id`, inspect `AwaitingConfirmation`, confirm once via `confirm`.",
      "4. Recovery: never replay blindly; on interruption/Unknown/Stale run `status --op-id <id>` then `resume`.",
    ].join("\n"),
    exit_codes: EXIT_CODES,
    workflows: WORKFLOWS,
    commands: REGISTRY,
  };
}

function formatHumanHelp(h) {
  const lines = [h.usage, "", h.instructions, "", "Commands:"];
  for (const [name, spec] of Object.entries(h.commands)) {
    lines.push(`  ${name} [${spec.kind}]: ${spec.description}`);
    if (spec.constraints.length)
      lines.push(`    Constraints: ${spec.constraints.join("; ")}`);
    for (const [key, optSpec] of Object.entries(spec.options)) {
      const tags = [optSpec.type];
      if (optSpec.required) tags.push("required");
      if (optSpec.repeatable) tags.push("repeatable");
      if (optSpec.enum) tags.push(`enum:${optSpec.enum.join("|")}`);
      if (optSpec.default !== undefined)
        tags.push(`default:${JSON.stringify(optSpec.default)}`);
      lines.push(`    --${key} (${tags.join(", ")})  ${optSpec.description}`);
    }
  }
  if (h.workflows?.length) {
    lines.push("", "Workflows (run `t-jira workflows` for structured JSON):");
    for (const wf of h.workflows) {
      lines.push(`  ${wf.name}: ${wf.summary}`);
      for (const step of wf.steps) lines.push(`    - ${step}`);
    }
  }
  lines.push("", "Exit codes:");
  for (const [code, desc] of Object.entries(h.exit_codes))
    lines.push(`  ${code}  ${desc}`);
  return lines.join("\n");
}

function sanitizeLogReason(value) {
  let text = String(redactSecrets(String(value ?? "")))
    .replace(/[\r\n\t]+/g, " ")
    .trim();
  text = text.replace(/\\\\[^\s'",;)}\]]+/g, "[PATH]");
  text = text.replace(/[A-Za-z]:[\\/][^\s'",;)}\]]+/g, "[PATH]");
  text = text.replace(
    /(^|[\s'"=(])\/(?:[^\s'",;)}\]]+\/)+[^\s'",;)}\]]*/g,
    "$1[PATH]"
  );
  text = text.replace(/\bhttps?:\/\/[^\s'"]+/gi, "[URL]");
  text = text.replace(/(\{[^}]{40,}\}|\[[^\]]{40,}\])/g, "[BODY]");
  return (text.length > 200 ? `${text.slice(0, 197)}...` : text) || null;
}

function classifyStateOutcome(command, result) {
  if (!result || typeof result !== "object") {
    return {
      exitCode: 1,
      state: null,
      errorCode: "RUNTIME_ERROR",
      errorReason: "Empty operation result",
    };
  }
  const state = typeof result.state === "string" ? result.state : null;
  if (state) {
    const okStates =
      command === "confirm"
        ? ["Completed"]
        : ["Completed", "AwaitingConfirmation"];
    if (okStates.includes(state))
      return { exitCode: 0, state, errorCode: null, errorReason: null };
    if (state === "MissingRequiredFields") {
      const ids = Array.isArray(result.model?.missingFields)
        ? result.model.missingFields.map((f) => f?.id).filter(Boolean)
        : [];
      return {
        exitCode: 1,
        state,
        errorCode: "MISSING_REQUIRED_FIELDS",
        errorReason: sanitizeLogReason(
          `Required Jira fields are missing${ids.length ? `: ${ids.join(", ")}` : ""}`
        ),
      };
    }
    if (state === "Stale")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_STALE",
        errorReason: sanitizeLogReason(
          result.message || "Operation plan is stale; create a new operation"
        ),
      };
    if (state === "Unknown" || state === "UnknownOutcome")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_UNKNOWN",
        errorReason: sanitizeLogReason(
          result.message ||
            "Operation outcome is unknown; inspect status or run resume"
        ),
      };
    if (state === "Failed")
      return {
        exitCode: 1,
        state,
        errorCode: "OPERATION_FAILED",
        errorReason: sanitizeLogReason(
          result.message || result.error || "Operation failed"
        ),
      };
    return {
      exitCode: 1,
      state,
      errorCode: "UNEXPECTED_STATE",
      errorReason: sanitizeLogReason(
        result.message || `Unexpected operation state: ${state}`
      ),
    };
  }
  if (command === "search") {
    const incomplete =
      Array.isArray(result.results) &&
      result.results.some((item) => !item?.completeness?.complete);
    return incomplete
      ? {
          exitCode: 6,
          state: null,
          errorCode: "INCOMPLETE_RESULT",
          errorReason: "One or more search terms returned incomplete results",
        }
      : { exitCode: 0, state: null, errorCode: null, errorReason: null };
  }
  if (result.completeness && result.completeness.comprehensive === false) {
    return {
      exitCode: 6,
      state: null,
      errorCode: "INCOMPLETE_RESULT",
      errorReason: "Result completeness is partial or truncated",
    };
  }
  return { exitCode: 0, state: null, errorCode: null, errorReason: null };
}

function makeTransport() {
  return new JiraTransport({
    origin: process.env.JIRA_BASE_URL ?? CONTRACT.origin,
    cookie: process.env.JIRA_SESSION_COOKIE,
    atlToken: process.env.JIRA_ATL_TOKEN,
    allowTestOrigin: process.env.JIRA_PROTOCOL_TEST_MODE === "1",
  });
}

function preScanTargetCommand(tokens) {
  for (let i = 0; i < tokens.length; i += 1) {
    if (
      tokens[i] === "--target-command" &&
      i + 1 < tokens.length &&
      !tokens[i + 1].startsWith("--")
    ) {
      return tokens[i + 1];
    }
  }
  return undefined;
}

function parse(argv, state) {
  let command;
  if (argv[0] && !argv[0].startsWith("--")) command = argv.shift();
  if (command && !Object.hasOwn(REGISTRY, command))
    throw new Error("Unknown command");
  state.command = command;

  let allowedSpec = command ? REGISTRY[command].options : {};
  if (command === "validate") {
    const target = preScanTargetCommand(argv);
    if (target && Object.hasOwn(REGISTRY, target) && target !== "validate") {
      state.helpCommand = target;
      allowedSpec = {
        "target-command": REGISTRY.validate.options["target-command"],
        ...REGISTRY[target].options,
      };
    }
  }

  const options = {};
  while (argv.length) {
    const token = argv.shift();
    if (!token.startsWith("--")) throw new Error("Unexpected argument");
    const key = token.slice(2);
    if (key === "help" || key === "json") {
      if (Object.hasOwn(options, key))
        throw new Error(`Duplicate option ${token}`);
      options[key] = true;
      continue;
    }
    if (!command || !Object.hasOwn(allowedSpec, key))
      throw new Error(`Unknown option ${token}`);
    const optSpec = allowedSpec[key];
    if (!argv.length || argv[0].startsWith("--"))
      throw new Error(`Missing value for ${token}`);
    const value = argv.shift();
    if (optSpec.repeatable) {
      options[key] = [...(options[key] ?? []), value];
    } else {
      if (Object.hasOwn(options, key))
        throw new Error(`Duplicate option ${token}`);
      options[key] = value;
    }
  }
  return { command, options };
}

function summarizeValidated(targetCommand, normalized) {
  if (targetCommand === "create-subtask" && normalized.mode === "batch") {
    return {
      opId: normalized.opId,
      mode: "batch",
      parent: normalized.parent,
      itemCount: normalized.items.length,
      ...(normalized.issueTypeId
        ? { issueTypeId: normalized.issueTypeId }
        : {}),
      ...(normalized.allowDuplicates
        ? { allowDuplicates: normalized.allowDuplicates }
        : {}),
    };
  }
  if (targetCommand === "create-subtask") {
    return {
      opId: normalized.opId,
      mode: "single",
      parent: normalized.parent,
      summary: normalized.summary,
      ...(normalized.issueTypeId
        ? { issueTypeId: normalized.issueTypeId }
        : {}),
      ...(normalized.fields
        ? { fieldKeys: Object.keys(normalized.fields).sort() }
        : {}),
    };
  }
  if (targetCommand === "create-backlog-issue") {
    return {
      opId: normalized.opId,
      summary: normalized.summary,
      fieldKeys: Object.keys(normalized.fields ?? {}).sort(),
    };
  }
  if (targetCommand === "comment") {
    return {
      opId: normalized.opId,
      issueKey: normalized.issueKey,
      fragmentCount: normalized.fragments.length,
    };
  }
  return normalized;
}

function emit(value) {
  console.log(JSON.stringify(redactSecrets(value)));
}

let requestValidated = false;
const parseState = { command: undefined, helpCommand: undefined };
const started = Date.now();
const rawArgs = process.argv.slice(2);
let errorCode = null;
let errorReason = null;
let loggedState = null;

try {
  const { command, options } = parse([...rawArgs], parseState);
  if (options.help || !command) {
    if (!command && !options.help) throw new Error("Command required");
    const h = buildHelp(command);
    if (options.json) emit(h);
    else console.log(formatHumanHelp(h));
  } else {
    const validated = await validateCommandRequest(command, options);
    if (command === "read-chunk") {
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
          "transition",
          "transition-to-status",
          "assign",
          "flag",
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
          result = await store.resume(validated.opId, makeTransport);
        } else {
          const transport = makeTransport();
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
          } else {
            result = await store.confirm(
              validated.opId,
              validated.digest,
              transport
            );
          }
        }
        emit(result);
      } else if (command === "extract" || command === "siblings") {
        const transport = makeTransport();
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
        const transport = makeTransport();
        result = await searchIssues(transport, validated);
        emit(
          await saveLargeResult(
            process.env.T_JIRA_CHUNK_DIR ??
              join(homedir(), ".t-jira", "chunks"),
            result
          )
        );
      } else if (command === "read-fields") {
        const transport = makeTransport();
        result = await readCompactFields(transport, {
          issueKey: validated.issueKey,
          fields: validated.fields.join(","),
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

  if (missingOperation) {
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
    error: {
      code,
      message,
      ...(Number.isInteger(error.status) ? { httpStatus: error.status } : {}),
      ...(["transition", "transition-to-status"].includes(cmd) && requestValidated
        ? { phase: "planning", mutation: "not_attempted" }
        : {}),
    },
    next_actions,
  });
  process.exitCode = exitCode;
} finally {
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
    if (opIndex >= 0 && opIndex + 1 < rawArgs.length) {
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
        command: Object.hasOwn(REGISTRY, rawArgs[0]) ? rawArgs[0] : null,
        args: names,
        op_id: opId,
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
  } catch {
    /* Logging must never change the operation result. */
  }
}
