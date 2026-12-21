// CLI argument parsing and validated request summaries for t-jira.
import { REGISTRY } from "./t-jira-registry.mjs";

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

// A malformed token may carry a credential or enrollment URI after "=" or as
// an unexpected positional value. Report only a bounded option-shaped prefix so
// no argv value ever reaches stdout, the log or an error reason.
function optionName(token) {
  const name = String(token).slice(2).split("=")[0];
  return /^[a-z][a-z0-9-]{0,63}$/.test(name) ? `--${name}` : "--<option>";
}

export function parse(argv, state) {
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
        throw new Error(`Duplicate option ${optionName(token)}`);
      options[key] = true;
      continue;
    }
    if (!command || !Object.hasOwn(allowedSpec, key))
      throw new Error(`Unknown option --<option>`);
    const optSpec = allowedSpec[key];
    if (optSpec.type === "flag") {
      if (Object.hasOwn(options, key))
        throw new Error(`Duplicate option ${optionName(token)}`);
      options[key] = true;
      continue;
    }
    if (!argv.length || argv[0].startsWith("--"))
      throw new Error(`Missing value for ${optionName(token)}`);
    const value = argv.shift();
    if (optSpec.repeatable) {
      options[key] = [...(options[key] ?? []), value];
    } else {
      if (Object.hasOwn(options, key))
        throw new Error(`Duplicate option ${optionName(token)}`);
      options[key] = value;
    }
  }
  return { command, options };
}

export function summarizeValidated(targetCommand, normalized) {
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
