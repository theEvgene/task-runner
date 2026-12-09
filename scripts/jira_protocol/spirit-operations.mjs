import { SpiritReadExecutor } from "./spirit-read.mjs";
import { JiraAmbiguousOutcome } from "./protocol.mjs";
import { JiraSessionError } from "../t-jira-session.mjs";

const HINT = "Use the authenticated Spirit Jira profile of the Lenovo worker. Do not retry an uncertain write; inspect the original operation.";
const fail = (code, message) => new JiraSessionError(code, message, HINT);
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
const id = value => (typeof value === "string" || Number.isSafeInteger(value)) && /^[1-9]\d*$/.test(String(value));
const issueKey = value => typeof value === "string" && /^LEL-\d+$/.test(value);
const PROJECT = "LEL";
const PROJECT_ID = "10848";

export function unavailable(message = "Spirit has no verified equivalent for this Jira operation") {
  return fail("JIRA_SPIRIT_CAPABILITY_UNAVAILABLE", message);
}

function safeArgs(argv) {
  // Conservative Win32 CreateProcess bound, including escaping, executable
  // and separators. Never truncate a field or let a value become an option.
  if (argv.some(value => typeof value !== "string" || value.includes("\0"))
      || argv.reduce((sum, value) => sum + value.length * 2 + 3, 0) > 28000)
    throw fail("JIRA_SPIRIT_INPUT_UNSUPPORTED", "Jira input cannot safely fit in the Spirit command arguments");
  return argv;
}

function argument(value, label) {
  if (typeof value !== "string" || !value.trim() || value.startsWith("-") || value.includes("\0"))
    throw fail("JIRA_SPIRIT_INPUT_UNSUPPORTED", `Unsupported Spirit ${label} argument`);
  return value;
}

// A finite operation adapter for the existing plan/readback port, not a
// generic HTTP client. Only the known requests below have Spirit mappings.
// HTTP status is intentionally absent: dp stdout is not an HTTP receipt.
export class SpiritOperationExecutor extends SpiritReadExecutor {
  executor = "spirit";
  subtaskTypes = new Map();

  async output(command, args) {
    const argv = safeArgs(["jira", ...command, "--jira-instance", "jira3", ...args]);
    return this.run(this.executable, argv, { env: this.env });
  }

  async document(command, args) {
    const output = await this.output(command, args);
    try {
      return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(output).trim());
    } catch {
      throw fail("JIRA_SPIRIT_FORMAT", "Spirit returned an invalid JSON document");
    }
  }

  async write(command, args, { text = false } = {}) {
    // All nonzero exits, malformed replies, timeout and lost output after
    // dispatch are uncertain. A plugin exit 2 can follow a persisted write.
    safeArgs(["jira", ...command, "--jira-instance", "jira3", ...args]);
    try {
      if (text) {
        await this.output(command, args);
        return null;
      }
      const result = await this.document(command, args);
      if (!object(result))
        throw fail("JIRA_SPIRIT_FORMAT", "Spirit write returned an unsupported result");
      return result;
    } catch (error) {
      throw new JiraAmbiguousOutcome("Spirit write outcome is unconfirmed; recover the original operation", { cause: error });
    }
  }

  async metadata() {
    this.subtaskTypes = new Map();
    const meta = await this.document(["create"], ["--project-key", PROJECT, "--show-meta", "--output", "json"]);
    // Do not assume a single type, invent required fields or infer subtask
    // identity from a display name. Require the complete live project model.
    const projects = meta?.projects;
    if (!Array.isArray(projects))
      throw unavailable("Spirit create metadata does not expose a complete project/type catalog");
    const matches = projects.filter(project => project?.key === PROJECT && String(project.id) === PROJECT_ID);
    const types = matches.length === 1 ? matches[0].issuetypes : null;
    if (!Array.isArray(types) || !types.length || types.some(type =>
      !object(type) || !id(type.id) || typeof type.name !== "string" || !type.name.trim() || typeof type.subtask !== "boolean"
    ) || new Set(types.map(type => String(type.id))).size !== types.length)
      throw unavailable("Spirit create metadata does not prove the LEL issue types");
    const subtaskTypes = new Map();
    for (const type of types.filter(type => type.subtask)) {
      if (!object(type.fields) || !object(type.fields.summary)
          || Object.values(type.fields).some(field => !object(field) || typeof field.required !== "boolean")
          || types.filter(other => other.name === type.name).length !== 1)
        throw unavailable("Spirit create metadata does not prove subtask fields and unique type");
      subtaskTypes.set(String(type.id), { name: type.name, fields: new Set(Object.keys(type.fields)) });
    }
    this.subtaskTypes = subtaskTypes;
    return meta;
  }

  subtaskArguments(fields) {
    if (!object(fields) || String(fields.project?.id) !== PROJECT_ID || !issueKey(fields.parent?.key))
      throw unavailable("Only live-model-validated LEL subtask creation is mapped to Spirit");
    const type = this.subtaskTypes.get(String(fields.issuetype?.id));
    if (!type) throw unavailable("No current Spirit subtask type metadata for this creation");
    const args = ["--project-key", PROJECT, "--issue-type", argument(type.name, "issue type"),
      "--summary", argument(fields.summary, "summary"), "--parent", fields.parent.key, "--output", "json"];
    for (const [field, value] of Object.entries(fields).sort(([a], [b]) => a.localeCompare(b))) {
      if (["project", "parent", "issuetype", "summary"].includes(field)) continue;
      if (!/^(?:[a-z][a-z0-9_]*|customfield_\d+)$/i.test(field) || value === undefined
          || (field !== "description" && !type.fields.has(field)))
        throw fail("JIRA_SPIRIT_INPUT_UNSUPPORTED", "Unsupported Spirit create field");
      args.push("--field", `${field}=${JSON.stringify(value)}`);
    }
    safeArgs(["jira", "create", "--jira-instance", "jira3", ...args]);
    return args;
  }

  async createSubtask(fields) {
    const result = await this.write(["create"], this.subtaskArguments(fields));
    if (!issueKey(result.key))
      throw new JiraAmbiguousOutcome("Spirit create did not return a confirmed LEL issue key");
    return { key: result.key };
  }

  async commentPage(key, query) {
    const raw = (await this.readIssue(key)).fields.comment;
    // The raw issue may contain only one page of comments. Never make a
    // partial collection look complete; this also gates comment writes.
    if (!object(raw) || raw.startAt !== 0 || !Number.isSafeInteger(raw.total)
        || raw.total < 0 || !Array.isArray(raw.comments) || raw.comments.length !== raw.total
        || raw.comments.some(comment => !object(comment) || !id(comment.id) || typeof comment.body !== "string")
        || new Set(raw.comments.map(comment => String(comment.id))).size !== raw.total)
      throw fail("JIRA_SPIRIT_COMMENTS_INCOMPLETE", "Spirit raw issue does not prove a complete comment collection");
    const startAt = query?.startAt ?? 0;
    const maxResults = query?.maxResults ?? 100;
    if (!Number.isSafeInteger(startAt) || startAt < 0 || startAt > raw.total
        || !Number.isSafeInteger(maxResults) || maxResults < 1)
      throw fail("JIRA_SPIRIT_FORMAT", "Invalid local comment page");
    return { startAt, maxResults, total: raw.total, comments: raw.comments.slice(startAt, startAt + maxResults) };
  }

  async available(key) {
    const value = await this.document(["workflow", "available"], ["--key", key, "--output", "json"]);
    if (value?.issueKey !== key || !Array.isArray(value.transitions)
        || value.total !== value.transitions.length
        || value.transitions.some(transition => !object(transition) || !id(transition.id)
          || typeof transition.name !== "string")
        || new Set(value.transitions.map(transition => String(transition.id))).size !== value.transitions.length)
      throw unavailable("Spirit workflow response does not prove the issue's available transitions");
    return value.transitions.map(transition => {
      const target = transition.targetStatus ?? transition.to?.id;
      // The form-free property must be explicit, not guessed from a
      // transition name or a missing field. Unknown forms remain blocked.
      const fieldsFree = object(transition.fields)
        && Object.values(transition.fields).every(field => field?.required === false);
      const formFree = transition.hasScreen !== true
        && (transition.hasTransitionView === false
          ? transition.fields === undefined || fieldsFree
          : transition.hasTransitionView === undefined && transition.hasScreen === false && fieldsFree);
      return { id: transition.id, name: transition.name,
        targetStatus: id(target) ? String(target) : null,
        hasTransitionView: !formFree };
    });
  }

  async request({ method = "GET", path, query, json, action, key, login, mutation = false }) {
    if (action === "available-transitions" && !mutation && method === "GET" && issueKey(key))
      return { payload: { transitions: await this.available(key) } };
    if (action === "assign" && mutation && method === "POST" && issueKey(key)
        && typeof login === "string" && /^[a-z0-9._@-]+$/i.test(login))
      return { payload: await this.write(["update"], ["--key", key, "--assignee", argument(login, "assignee"), "--output", "json"]) };
    if (!action && method === "GET" && !mutation && path === "/rest/api/2/issue/createmeta"
        && query?.projectKeys === PROJECT && query.expand === "projects.issuetypes.fields")
      return { payload: await this.metadata() };
    if (!action && method === "POST" && mutation && path === "/rest/api/2/issue")
      return { payload: await this.createSubtask(json?.fields) };
    const match = typeof path === "string" && /^\/rest\/api\/2\/issue\/(LEL-\d+)(?:\/(comment|transitions))?$/.exec(path);
    if (action || !match) throw unavailable();
    const [, issue, suffix] = match;
    if (method === "GET" && !mutation && !suffix)
      return { payload: await this.readIssue(issue) };
    if (method === "GET" && !mutation && suffix === "comment")
      return { payload: await this.commentPage(issue, query) };
    if (method === "POST" && mutation && suffix === "comment" && typeof json?.body === "string")
      return { payload: await this.write(["comment"], ["--key", issue, "--text", argument(json.body, "comment")], { text: true }) };
    if (method === "POST" && mutation && suffix === "transitions" && id(json?.transition?.id))
      return { payload: await this.write(["workflow", "move"], ["--key", issue, "--id", String(json.transition.id), "--output", "json"]) };
    throw unavailable();
  }
}
