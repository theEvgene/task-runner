import { createHash, randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import { BridgeRouteError } from "./bridge-config.mjs";

const UNSAFE = /["\0\r\n]/;
const MAX_RENDERED_COMMAND = 24000;

export function resolveLauncher(cfg) {
  const dir = String(cfg.lenovo_jira_working_dir ?? "").replace(/[\\/]+$/, "");
  if (!dir)
    throw new BridgeRouteError(
      "bridge_config_missing",
      "lenovo_jira_working_dir is required for the Dell entry",
      { details: { field: "lenovo_jira_working_dir" } }
    );
  return `${dir}\\scripts\\resolve.ps1`;
}

export function canonicalOptions(options) {
  return Object.fromEntries(
    Object.keys(options)
      .sort()
      .map((key) => [key, options[key]])
  );
}

export function requestDigest(command, options) {
  return createHash("sha256")
    .update(JSON.stringify({ command, options: canonicalOptions(options) }))
    .digest("hex");
}

export function deriveJobId(opId, command, digest) {
  return createHash("sha256")
    .update(`t-jira-bridge/1\n${opId}\n${command}\n${digest}`)
    .digest("hex")
    .slice(0, 32);
}

export function generateJobId() {
  return randomBytes(16).toString("hex");
}

function stagingRoot(cfg) {
  if (!cfg.shared_dell_dir || !cfg.shared_lenovo_dir) {
    throw new BridgeRouteError(
      "input_staging_required",
      "File inputs for a Dell-originated Jira call require shared_dell_dir and shared_lenovo_dir",
      {
        hint: "Configure both shared folders in lan-bridge.json, or run the same command on Lenovo with --mode lenovo-local",
        details: { missing: ["shared_dell_dir", "shared_lenovo_dir"] },
      }
    );
  }
  return {
    dell: join(cfg.shared_dell_dir, "t-jira-staging"),
    lenovo: `${String(cfg.shared_lenovo_dir).replace(/[\\/]+$/, "")}\\t-jira-staging`,
  };
}

const FILE_FLAGS = Object.freeze({
  comment: ["--fragments"],
  "create-subtask": ["--file"],
  edit: ["--description-file"],
});

function stageFile({ command, flag, value, cfg, opId }) {
  const roots = stagingRoot(cfg);
  let bytes;
  try {
    bytes = readFileSync(value);
  } catch (error) {
    throw new BridgeRouteError(
      "input_unreadable",
      `Cannot read ${flag} input: ${error.message}`,
      { details: { flag } }
    );
  }
  if (bytes.length === 0 || bytes.length > 2 * 1024 * 1024) {
    throw new BridgeRouteError(
      "input_unreadable",
      `${flag} input must be between 1 byte and 2 MiB`,
      { details: { flag, bytes: bytes.length } }
    );
  }
  mkdirSync(roots.dell, { recursive: true });
  const name = `t-jira-${opId ?? "read"}-${flag.replace(/^-+/, "")}-${randomBytes(6).toString("hex")}.json`;
  const local = join(roots.dell, name);
  writeFileSync(local, bytes, { flag: "wx" });
  return { local, remote: `${roots.lenovo}\\${name}`, flag };
}

function encodePart(index, value) {
  const name = `T_JIRA_BRIDGE_ARG_${index}`;
  return { ref: name, value: String(value) };
}

export function buildBridgeRequest({
  command,
  args,
  cfg,
  opId,
  stagedOut = [],
}) {
  const fileFlags = FILE_FLAGS[command] ?? [];
  const staged = new Map();
  for (let i = 0; i < args.length - 1; i += 1) {
    if (fileFlags.includes(args[i])) {
      const stagedFile = stageFile({
        command,
        flag: args[i],
        value: args[i + 1],
        cfg,
        opId,
      });
      staged.set(args[i + 1], stagedFile);
      stagedOut.push(stagedFile.local);
    }
  }

  const launcher = resolveLauncher(cfg);
  if (UNSAFE.test(launcher)) {
    throw new BridgeRouteError(
      "bridge_config_invalid",
      "lenovo_jira_working_dir contains a character the signed transport cannot carry",
      { details: { field: "lenovo_jira_working_dir" } }
    );
  }

  const parts = [launcher];
  const env = new Map();
  let renderedBytes = launcher.length + 64;
  args.forEach((arg, index) => {
    const value = staged.get(arg)?.remote ?? arg;
    if (UNSAFE.test(value)) {
      const encoded = encodePart(index, value);
      parts.push({ env: encoded.ref });
      env.set(encoded.ref, encoded.value);
      renderedBytes +=
        Math.ceil((encoded.value.length * 4) / 3) + encoded.ref.length + 40;
    } else {
      parts.push(value);
      renderedBytes += value.length + 4;
    }
  });
  parts.push("--mode", "lenovo-local");
  renderedBytes += 32;
  if (renderedBytes > MAX_RENDERED_COMMAND) {
    throw new BridgeRouteError(
      "bridge_command_too_large",
      "Rendered Lenovo command exceeds the safe signed transport size",
      {
        hint: "Split the request into smaller file-backed inputs or run it directly on Lenovo",
        details: { rendered_bytes: renderedBytes, limit: MAX_RENDERED_COMMAND },
      }
    );
  }

  if (cfg.shared_dell_dir && cfg.shared_lenovo_dir) {
    env.set(
      "T_JIRA_CHUNK_DIR",
      `${String(cfg.shared_lenovo_dir).replace(/[\\/]+$/, "")}\\t-jira-chunks`
    );
  }

  return {
    parts,
    env: Object.fromEntries(env),
    staged: stagedOut,
  };
}

export function dellChunkDir(cfg) {
  if (!cfg.shared_dell_dir || !cfg.shared_lenovo_dir) return null;
  return join(cfg.shared_dell_dir, "t-jira-chunks");
}
