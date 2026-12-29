import { readFile } from "node:fs/promises";
import {
  parseBatchFile,
  loadBatchFile,
  normalizeSummary,
} from "./jira_protocol/batch-parse.mjs";
import { planComment } from "./jira_protocol/operations-comment.mjs";
import { assertIssueKey, integer } from "./jira_protocol/operations.mjs";
import { parseFieldList } from "./jira_protocol/read-fields.mjs";
import { assertAssigneeLogin } from "./jira_protocol/siblings.mjs";
import { prohibitedCreateFieldReason } from "./jira_protocol/create-guards.mjs";
import { validateOpId } from "./t-jira-store.mjs";

import { REGISTRY } from "./t-jira-registry.mjs";

function parseStrictInt(
  raw,
  name,
  { min = 1, max = Number.MAX_SAFE_INTEGER } = {}
) {
  const text = String(raw ?? "").trim();
  if (!/^(?:0|[1-9]\d*)$/.test(text))
    throw new Error(`--${name} must be an integer`);
  const parsed = Number(text);
  if (!Number.isSafeInteger(parsed) || parsed < min || parsed > max) {
    throw new Error(
      `--${name} must be an integer ${max === Number.MAX_SAFE_INTEGER ? `>= ${min}` : `between ${min} and ${max}`}`
    );
  }
  return parsed;
}

function parseNonEmpty(raw, name) {
  const text = String(raw ?? "").trim();
  if (!text) throw new Error(`--${name} must be a non-empty string`);
  return text;
}

function parseJsonStrings(raw, name) {
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error(`--${name} must be valid JSON`);
  }
  if (
    !Array.isArray(parsed) ||
    !parsed.length ||
    parsed.some((v) => typeof v !== "string" || !v.trim())
  ) {
    throw new Error(
      `--${name} must be a non-empty JSON array of non-empty strings`
    );
  }
  return parsed;
}

function parseJsonFields(raw, reservedKeys) {
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error("--fields must be valid JSON");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed))
    throw new Error("--fields must be a JSON object");
  const fields = {};
  for (const [key, value] of Object.entries(parsed)) {
    if (!key || !key.trim())
      throw new Error("--fields must not contain an empty field name");
    if (reservedKeys.includes(key))
      throw new Error(`--fields must not include managed field '${key}'`);
    const prohibited = prohibitedCreateFieldReason(key);
    if (prohibited)
      throw new Error(
        `--fields must not include prohibited field '${key}': ${prohibited}`
      );
    if (
      typeof value !== "string" &&
      !(typeof value === "number" && Number.isFinite(value)) &&
      typeof value !== "boolean"
    ) {
      throw new Error(
        `--fields.${key} must be a string, finite number, or boolean`
      );
    }
    fields[key] = value;
  }
  return fields;
}

async function readJsonFile(filePath, optionName) {
  let text;
  try {
    text = await readFile(filePath, "utf8");
  } catch {
    throw new Error(`--${optionName} file is missing or unreadable`);
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(`--${optionName} file is not valid JSON`);
  }
}

async function readTextFile(filePath, optionName) {
  let text;
  try {
    text = await readFile(filePath, "utf8");
  } catch {
    throw new Error(`--${optionName} file is missing or unreadable`);
  }
  return text.charCodeAt(0) === 0xfeff ? text.slice(1) : text;
}

function parseEditMetaFields(raw) {
  const items = String(raw ?? "")
    .split(",")
    .map((part) => part.trim())
    .filter(Boolean);
  if (items.length === 0)
    throw new Error("--fields must list at least one editmeta field");
  const fields = [];
  for (const field of items) {
    if (!/^(?:[a-z][a-z0-9_]*|customfield_\d+)$/i.test(field))
      throw new Error(`--fields contains an invalid field id: ${field}`);
    if (!fields.includes(field)) fields.push(field);
  }
  return fields;
}

function parseChecklistFields(raw) {
  const values = Array.isArray(raw) ? raw : raw === undefined ? [] : [raw];
  const fields = [];
  for (const value of values) {
    const field = String(value ?? "")
      .trim()
      .toLowerCase();
    if (!/^customfield_\d+$/.test(field))
      throw new Error("checklist fields must be customfield_<digits>");
    if (!fields.includes(field)) fields.push(field);
  }
  return fields;
}

export async function validateCommandRequest(command, options) {
  const spec = REGISTRY[command];
  if (!spec) throw new Error("Unknown command");

  if (command === "validate") {
    const target = options["target-command"];
    if (target === undefined) {
      return {
        legacyReadFields: true,
        targetCommand: "read-fields",
        normalized: {
          issue: assertIssueKey(options.issue),
          fields: parseFieldList(options.fields),
        },
      };
    }
    if (!Object.hasOwn(REGISTRY, target) || target === "validate")
      throw new Error("Unknown or unsupported --target-command");
    const {
      ["target-command"]: _t,
      help: _h,
      json: _j,
      ...forwarded
    } = options;
    return {
      legacyReadFields: false,
      targetCommand: target,
      normalized: await validateCommandRequest(target, forwarded),
    };
  }

  for (const req of spec.required_options) {
    if (options[req] === undefined) throw new Error(`--${req} is required`);
  }
  if (
    command === "auth-login" &&
    (options["activate-profile"] ||
      options["expected-profile-sha256"] !== undefined)
  ) {
    if (
      options["activate-profile"] !== true ||
      options["confirm-legacy-pause"] ||
      !/^[a-f0-9]{64}$/.test(options["expected-profile-sha256"])
    )
      throw new Error(
        "Activation requires --activate-profile and --expected-profile-sha256 (64 lowercase hex characters) alone"
      );
  }
  if (["workflows", "auth-login", "auth-check", "auth-close"].includes(command))
    return {};
  if (command === "doctor" || command === "readiness") {
    return {
      issueKey:
        options.issue !== undefined ? assertIssueKey(options.issue) : "LEL-1",
    };
  }
  if (command === "recover-session") {
    if (options.plan !== true) throw new Error("--plan is required");
    const issueKey =
      options.issue !== undefined ? assertIssueKey(options.issue) : "LEL-1";
    const opId =
      options["op-id"] !== undefined
        ? validateOpId(options["op-id"])
        : undefined;
    return {
      plan: true,
      issueKey,
      ...(opId !== undefined ? { opId } : {}),
    };
  }
  if (command === "read-fields")
    return {
      issueKey: assertIssueKey(options.issue),
      fields: parseFieldList(options.fields),
    };
  if (command === "extract") {
    return {
      issueKey: assertIssueKey(options.issue),
      ...(options["page-size"] !== undefined
        ? {
            pageSize: parseStrictInt(options["page-size"], "page-size", {
              min: 1,
            }),
          }
        : {}),
      ...(options["max-pages"] !== undefined
        ? {
            maxPages: parseStrictInt(options["max-pages"], "max-pages", {
              min: 1,
            }),
          }
        : {}),
    };
  }
  if (command === "siblings")
    return {
      issueKey: assertIssueKey(options.issue),
      assignee: assertAssigneeLogin(options.assignee),
    };
  if (command === "read-chunk") {
    const id = String(options.id ?? "");
    if (
      !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(
        id
      )
    )
      throw new Error("Invalid result ID");
    return {
      id,
      ...(options.pages !== undefined
        ? { pages: parseStrictInt(options.pages, "pages", { max: 3 }) }
        : {}),
      offset: String(parseStrictInt(options.offset, "offset", { min: 0 })),
    };
  }
  if (command === "search") {
    if (options.instance !== "jira3")
      throw new Error("--instance must be jira3");
    const project = parseNonEmpty(options.project, "project");
    const terms = parseJsonStrings(options.terms, "terms");
    const statuses =
      options.statuses !== undefined
        ? parseJsonStrings(options.statuses, "statuses")
        : undefined;
    let includeDescription;
    if (options["include-description"] !== undefined) {
      if (!["true", "false"].includes(options["include-description"]))
        throw new Error("--include-description must be true or false");
      includeDescription = options["include-description"] === "true";
    }
    const pageSize =
      options["page-size"] !== undefined
        ? parseStrictInt(options["page-size"], "page-size", {
            min: 1,
            max: 100,
          })
        : undefined;
    const maxPages =
      options["max-pages"] !== undefined
        ? parseStrictInt(options["max-pages"], "max-pages", {
            min: 1,
            max: 100,
          })
        : undefined;
    return {
      instance: "jira3",
      project,
      terms,
      ...(statuses !== undefined ? { statuses } : {}),
      ...(includeDescription !== undefined ? { includeDescription } : {}),
      ...(pageSize !== undefined ? { pageSize } : {}),
      ...(maxPages !== undefined ? { maxPages } : {}),
    };
  }

  if (command === "edit-meta")
    return {
      issueKey: assertIssueKey(options.issue),
      reportFields:
        options.fields !== undefined ? parseEditMetaFields(options.fields) : [],
      checklistFields: parseChecklistFields(options["checklist-field"]),
    };

  const opId = validateOpId(options["op-id"]);
  if (command === "status" || command === "resume") return { opId };
  if (command === "confirm")
    return { opId, digest: parseNonEmpty(options.digest, "digest") };
  if (command === "ensure") {
    const issueKey = assertIssueKey(options.issue);
    let assignee;
    if (options.assignee !== undefined) {
      const text = String(options.assignee).trim();
      if (text.toLowerCase() === "me") assignee = "me";
      else if (/^[a-z0-9._@-]+$/i.test(text)) assignee = text;
      else throw new Error("--assignee must be an exact Jira login or me");
    }
    let status;
    if (options.status !== undefined) {
      status = parseNonEmpty(options.status, "status");
      if (/^[0-9.\s]+$/.test(status) && !/^[1-9]\d*$/.test(status))
        throw new Error(
          "--status must be a positive numeric status ID or unambiguous status name"
        );
    }
    if (assignee === undefined && status === undefined)
      throw new Error("ensure requires --assignee and/or --status");
    return {
      opId,
      issueKey,
      ...(assignee !== undefined ? { assignee } : {}),
      ...(status !== undefined ? { status } : {}),
    };
  }
  if (command === "comment") {
    const issueKey = assertIssueKey(options.issue);
    const fragments = await readJsonFile(options.fragments, "fragments");
    planComment({ issueKey, fragments });
    return { opId, issueKey, fragments };
  }
  if (command === "create-backlog-issue") {
    const summary = parseNonEmpty(options.summary, "summary");
    const fields =
      options.fields !== undefined
        ? parseJsonFields(options.fields, [
            "project",
            "issuetype",
            "pid",
            "atl_token",
            "formToken",
          ])
        : {};
    return {
      opId,
      summary,
      ...(options.description !== undefined
        ? { description: options.description }
        : {}),
      fields,
    };
  }
  if (command === "create-subtask") {
    const parent = assertIssueKey(options.parent);
    const issueTypeId =
      options["issue-type-id"] !== undefined
        ? String(
            parseStrictInt(options["issue-type-id"], "issue-type-id", {
              min: 1,
            })
          )
        : undefined;
    const hasFile = options.file !== undefined;
    const hasSingle =
      options.summary !== undefined ||
      options.description !== undefined ||
      options.fields !== undefined;
    if (hasFile && hasSingle)
      throw new Error(
        "--file is mutually exclusive with --summary, --description, and --fields"
      );
    if (!hasFile && options.summary === undefined)
      throw new Error("Either --summary or --file is required");
    if (!hasFile && options["allow-duplicate"]?.length)
      throw new Error("--allow-duplicate requires --file");
    if (hasFile) {
      const allowDuplicates = (options["allow-duplicate"] ?? []).map((v) => {
        if (!normalizeSummary(v))
          throw new Error("--allow-duplicate entries must be non-empty");
        return v;
      });
      let text;
      try {
        text = await loadBatchFile(options.file);
      } catch {
        throw new Error("--file is unreadable or missing");
      }
      return {
        opId,
        mode: "batch",
        parent,
        items: parseBatchFile(text),
        ...(issueTypeId !== undefined ? { issueTypeId } : {}),
        ...(allowDuplicates.length ? { allowDuplicates } : {}),
      };
    }
    const summary = parseNonEmpty(options.summary, "summary");
    const fields =
      options.fields !== undefined
        ? parseJsonFields(options.fields, ["parent", "project", "issuetype"])
        : undefined;
    return {
      opId,
      mode: "single",
      parent,
      summary,
      ...(options.description !== undefined
        ? { description: options.description }
        : {}),
      ...(issueTypeId !== undefined ? { issueTypeId } : {}),
      ...(fields !== undefined ? { fields } : {}),
    };
  }
  if (command === "transition") {
    return {
      opId,
      issueKey: assertIssueKey(options.issue),
      transitionId: integer(
        parseStrictInt(options["transition-id"], "transition-id", { min: 1 }),
        "transition-id"
      ),
      targetColumn: integer(
        parseStrictInt(options["target-column"], "target-column", { min: 1 }),
        "target-column"
      ),
    };
  }
  if (command === "transition-to-status") {
    const issueKey = assertIssueKey(options.issue);
    const status = parseNonEmpty(options.status, "status");
    if (/^[0-9.\s]+$/.test(status) && !/^[1-9]\d*$/.test(status))
      throw new Error(
        "--status must be a positive numeric status ID or unambiguous status name"
      );
    let via;
    if (options.via !== undefined) {
      const parts = String(options.via)
        .split(",")
        .map((v) => v.trim());
      if (!parts.length || parts.some((v) => !/^[1-9]\d*$/.test(v)))
        throw new Error(
          "--via must be comma-separated positive numeric status IDs"
        );
      if (!/^[1-9]\d*$/.test(status))
        throw new Error(
          "--status must be a positive numeric status ID when --via is specified"
        );
      via = parts.join(",");
    }
    return { opId, issueKey, status, ...(via !== undefined ? { via } : {}) };
  }
  if (command === "assign")
    return {
      opId,
      issueKey: assertIssueKey(options.issue),
      assignee: assertAssigneeLogin(options.assignee),
    };
  if (command === "flag") {
    const issueKey = assertIssueKey(options.issue);
    if (!["add", "remove"].includes(options.action))
      throw new Error("--action must be add or remove");
    return {
      opId,
      issueKey,
      action: options.action,
      comment: parseNonEmpty(options.comment, "comment"),
    };
  }
  if (command === "edit") {
    const issueKey = assertIssueKey(options.issue);
    const expectedHash = String(options["expected-hash"] ?? "")
      .trim()
      .toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(expectedHash))
      throw new Error("--expected-hash must be a 64-character hex digest");
    if (
      options.description !== undefined &&
      options["description-file"] !== undefined
    )
      throw new Error(
        "--description is mutually exclusive with --description-file"
      );
    const clearChecklist = parseChecklistFields(options["clear-checklist"]);
    let description;
    if (options["description-file"] !== undefined) {
      description = await readTextFile(
        options["description-file"],
        "description-file"
      );
      if (!description.length)
        throw new Error("--description-file must not be empty");
    } else if (options.description !== undefined) {
      description = String(options.description);
    }
    if (description === undefined && clearChecklist.length === 0)
      throw new Error(
        "edit requires --description, --description-file, or --clear-checklist"
      );
    return {
      opId,
      issueKey,
      expectedHash,
      ...(description !== undefined ? { description } : {}),
      ...(clearChecklist.length ? { clearChecklist } : {}),
    };
  }
  throw new Error("Unknown command");
}
