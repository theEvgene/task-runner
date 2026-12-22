#!/usr/bin/env node
// Shared skill-install recognition for issue #159. Read-only: lstat,
// readlink and file hashing only, never checkout/skill mutation. Both
// apply-host.mjs (executable rollout path) and diagnose-checkouts.mjs
// (read-only diagnosis) classify the same way so the operator sees the
// same basis before any change.
//
// Two managed models are standard and never overwritten blindly:
// - managed copy: a real directory carrying runtime-manifest.json with
//   schema cli-jira-skill-runtime/1. Current when the manifest matches the
//   assessed revision AND every listed payload file hashes to its manifest
//   entry (a changed copy refuses as foreign). Stale when the manifest is
//   schema-valid but made for another revision (proven owned, updatable
//   only through the compatible reinstall route after ownership is
//   re-proven against the pre-mutation revision).
// - managed junction: a link (Windows junction or symlink) resolving
//   exactly to <checkout>/skills/<name> with SKILL.md present. It follows
//   the checkout across revisions, so it needs no reinstall; a link
//   anywhere else (another checkout, PAT sources, broken target) is
//   foreign and refuses before any overwrite.
// Anything else (missing entry, file, dir without a managed manifest,
// changed copy, mixed junction+copy models in one dir) maps to missing,
// partial-install or ownership-conflict, never to silent success.
import { createHash } from "node:crypto";
import {
  existsSync,
  lstatSync,
  readFileSync,
  readlinkSync,
  readdirSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";

export const MANIFEST_SCHEMA = "cli-jira-skill-runtime/1";
export const T_JIRA_MANIFEST_SCHEMA = "t-jira-install/1";
export const T_JIRA_BRIDGE_ENTRY = "scripts/lan_bridge/lan_bridge.py";

export const T_JIRA_BRIDGE_RUNTIME = [
  "scripts/t_jira/bridge-argv.mjs",
  "scripts/t_jira/bridge-client.mjs",
  "scripts/t_jira/bridge-config.mjs",
  "scripts/t_jira/bridge-route.mjs",
  "scripts/t_jira/bridge-state.mjs",
  "scripts/t_jira/bridge_runner.py",
  "scripts/lan_bridge/bridge_errors.py",
  "scripts/lan_bridge/file_queue.py",
  "scripts/lan_bridge/job_payload.py",
  T_JIRA_BRIDGE_ENTRY,
  "scripts/lan_bridge/syntax.py",
  "scripts/dell_lan/shell_command.py",
];

export const LEGACY_RUNTIME_FILES = [
  "scripts/jira-protocol.mjs",
  "scripts/jira_protocol/protocol.mjs",
  "scripts/jira_protocol/operations.mjs",
  "scripts/jira_protocol/operations-shared.mjs",
  "scripts/jira_protocol/operations-transition.mjs",
  "scripts/jira_protocol/operations-assign.mjs",
  "scripts/jira_protocol/operations-epic.mjs",
  "scripts/jira_protocol/operations-subtask.mjs",
  "scripts/jira_protocol/operations-flag.mjs",
  "scripts/jira_protocol/route.mjs",
  "scripts/jira_protocol/batch.mjs",
  "scripts/jira_protocol/batch-parse.mjs",
  "scripts/jira_protocol/batch-journal.mjs",
  "scripts/jira_protocol/batch-plan.mjs",
  "scripts/jira_protocol/batch-execute.mjs",
  "scripts/jira_protocol/handoff.mjs",
  "scripts/jira_protocol/extract.mjs",
  "scripts/jira_protocol/siblings.mjs",
  "scripts/jira_protocol/read-fields.mjs",
  "scripts/jira_protocol/html-form.mjs",
  "docs/jira-protocol.md",
  "docs/jira-protocol-subtasks.md",
  "docs/jira-protocol-batch.md",
  "docs/jira-protocol-handoff.md",
  "docs/jira-protocol-read-fields.md",
];

export const LEGACY_SKILL_NAMES = [
  "cli-create-lel-service-backlog-issue",
  "cli-assign-jira-issue",
  "cli-transition-jira-issue",
  "cli-transition-jira-status",
  "cli-extract-jira-content",
  "cli-find-sibling-issues",
  "cli-read-selected-fields",
  "cli-flag-jira-issue",
  "cli-create-jira-subtask",
  "cli-create-jira-subtasks",
];

export function isTJiraTree(paths) {
  return Array.isArray(paths) && paths.includes("skills/t-jira/SKILL.md");
}

// Every t-jira package member is UTF-8 text. Its installed bytes are
// independent of the source checkout's Git end-of-line setting.
export function tJiraPackageBytes(bytes) {
  return Buffer.from(bytes.toString("utf8").replace(/\r\n/g, "\n"), "utf8");
}

// One predicate for the packaged runtime paths, shared by source collection
// and installed-manifest validation. The Dell bridge package includes the
// transport modules and the signed-queue helper its launcher runs from any cwd.
export function isTJiraRuntimePath(path) {
  return (
    /^scripts\/t-jira[^/]*\.mjs$/.test(path) ||
    path === "scripts/t_jira/timings.mjs" ||
    /^scripts\/jira_protocol\/[^/]+\.mjs$/.test(path) ||
    T_JIRA_BRIDGE_RUNTIME.includes(path)
  );
}

export function collectTJiraSources(paths, { requireEntry = true } = {}) {
  const sources = {
    "SKILL.md": "skills/t-jira/SKILL.md",
    "scripts/resolve.ps1": "skills/t-jira/scripts/resolve.ps1",
  };
  const runtimePaths = paths ?? [];
  const hasBridge = runtimePaths.includes(T_JIRA_BRIDGE_ENTRY);
  for (const path of runtimePaths) {
    if (
      isTJiraRuntimePath(path) &&
      (hasBridge || !T_JIRA_BRIDGE_RUNTIME.includes(path))
    ) {
      sources[path] = path;
    }
  }
  if (requireEntry && !sources["scripts/t-jira.mjs"]) {
    throw new Error("target is missing scripts/t-jira.mjs");
  }
  return sources;
}

export function collectRevisionSources(paths, { requireEntry = true } = {}) {
  const isTJira = isTJiraTree(paths);
  if (isTJira) {
    return {
      isTJira: true,
      sources: collectTJiraSources(paths, { requireEntry }),
    };
  }
  return {
    isTJira: false,
    sources: Object.fromEntries(
      LEGACY_RUNTIME_FILES.map((path) => [path, path])
    ),
  };
}

export function resolveSkillPolicy({ isTJira, hostLabel = "unknown" }) {
  if (!isTJira) {
    return {
      required: true,
      install: true,
      names: LEGACY_SKILL_NAMES,
      modelHint: null,
      reason: null,
    };
  }
  if (hostLabel === "dell") {
    return {
      required: false,
      install: false,
      names: [],
      modelHint: "none",
      reason: "t-jira not required on dell",
    };
  }
  return {
    required: true,
    install: true,
    names: ["t-jira"],
    modelHint: null,
    reason: null,
  };
}

function copyFiles(dir, prefix = "") {
  return readdirSync(dir, { withFileTypes: true })
    .flatMap((entry) => {
      const key = prefix ? `${prefix}/${entry.name}` : entry.name;
      if (entry.isDirectory()) return copyFiles(join(dir, entry.name), key);
      if (entry.isFile()) return [key];
      throw new Error("unsupported entry");
    })
    .sort();
}

// Same runtime->manifest transform the copy installer writes:
// docs/jira-protocol*.md payloads land under references/ in the install.
export function buildExpectedManifest(fresh) {
  const expected = { ...fresh };
  expected["references/jira-protocol.md"] = fresh["docs/jira-protocol.md"];
  expected["references/jira-protocol-subtasks.md"] =
    fresh["docs/jira-protocol-subtasks.md"];
  expected["references/jira-protocol-batch.md"] =
    fresh["docs/jira-protocol-batch.md"];
  expected["references/jira-protocol-handoff.md"] =
    fresh["docs/jira-protocol-handoff.md"];
  expected["references/jira-protocol-read-fields.md"] =
    fresh["docs/jira-protocol-read-fields.md"];
  delete expected["docs/jira-protocol.md"];
  delete expected["docs/jira-protocol-subtasks.md"];
  delete expected["docs/jira-protocol-batch.md"];
  delete expected["docs/jira-protocol-handoff.md"];
  delete expected["docs/jira-protocol-read-fields.md"];
  return expected;
}

// Manifest keys double as install-relative paths (references/* included).
export function installedPathForKey(dir, key) {
  return join(dir, key);
}

// Resolved link target or null when the entry is not a link (plain dir,
// file, missing). Works for Windows junctions and symlinks alike.
export function linkTargetOf(entryPath) {
  let raw;
  try {
    raw = readlinkSync(entryPath);
  } catch {
    return null;
  }
  if (!raw) return null;
  return resolve(dirname(entryPath), String(raw));
}

function samePath(a, b) {
  if (process.platform === "win32") return a.toLowerCase() === b.toLowerCase();
  return a === b;
}

// A junction is managed only when it points exactly into the rollout
// checkout being assessed and the skill source is present there. Links
// into any other checkout stay foreign: ownership is ambiguous there.
export function assessJunction({ entryPath, checkout, name }) {
  const target = linkTargetOf(entryPath);
  if (!target) return { isLink: false, target: null };
  const expected = resolve(join(checkout, "skills", name));
  if (!samePath(target, expected)) {
    return {
      isLink: true,
      ok: false,
      target,
      detail: `foreign link -> ${target}`,
    };
  }
  if (!existsSync(join(expected, "SKILL.md"))) {
    return {
      isLink: true,
      ok: false,
      target,
      detail: "junction target has no SKILL.md",
    };
  }
  return { isLink: true, ok: true, target };
}

function hashFile(path) {
  return createHash("sha256").update(readFileSync(path)).digest("hex");
}

// Per-skill verdict. state is one of: missing, junction-current,
// copy-current, copy-stale, foreign. Only the first three carry a proven
// model; foreign always names its basis in detail.
export function assessSkillEntry({ skillsDir, name, checkout, fresh }) {
  const dir = join(skillsDir, name);
  let st;
  try {
    st = lstatSync(dir);
  } catch (error) {
    if (error?.code === "ENOENT")
      return {
        name,
        kind: "missing",
        state: "missing",
        linkTarget: null,
        detail: "not installed",
      };
    return {
      name,
      kind: "unknown",
      state: "foreign",
      linkTarget: null,
      detail: "unreadable entry",
    };
  }
  const junction = assessJunction({ entryPath: dir, checkout, name });
  if (junction.isLink) {
    if (junction.ok) {
      return {
        name,
        kind: "link",
        state: "junction-current",
        model: "junction",
        linkTarget: junction.target,
        detail: `managed junction -> ${join(checkout, "skills", name)}`,
      };
    }
    return {
      name,
      kind: "link",
      state: "foreign",
      linkTarget: junction.target,
      detail: junction.detail,
    };
  }
  if (!st.isDirectory()) {
    return {
      name,
      kind: "file",
      state: "foreign",
      linkTarget: null,
      detail: "not a directory or managed link",
    };
  }
  let manifest;
  try {
    manifest = JSON.parse(
      readFileSync(join(dir, "runtime-manifest.json"), "utf8")
    );
  } catch {
    return {
      name,
      kind: "dir",
      state: "foreign",
      linkTarget: null,
      detail: "no managed manifest",
    };
  }
  if (
    ![MANIFEST_SCHEMA, T_JIRA_MANIFEST_SCHEMA].includes(manifest?.schema) ||
    (manifest.schema === T_JIRA_MANIFEST_SCHEMA && name !== "t-jira") ||
    typeof manifest.files !== "object" ||
    manifest.files === null ||
    Array.isArray(manifest.files)
  ) {
    return {
      name,
      kind: "dir",
      state: "foreign",
      linkTarget: null,
      detail: "no managed manifest",
    };
  }
  if (manifest.schema === T_JIRA_MANIFEST_SCHEMA) {
    try {
      const keys = Object.keys(manifest.files);
      if (
        !keys.includes("SKILL.md") ||
        !keys.includes("scripts/t-jira.mjs") ||
        keys.some(
          (key) =>
            !(
              key === "SKILL.md" ||
              key === "scripts/resolve.ps1" ||
              isTJiraRuntimePath(key)
            ) || !/^[a-f0-9]{64}$/.test(manifest.files[key])
        ) ||
        JSON.stringify(copyFiles(dir)) !==
          JSON.stringify([...keys, "runtime-manifest.json"].sort())
      )
        throw new Error("invalid file set");
    } catch {
      return {
        name,
        kind: "dir",
        state: "foreign",
        linkTarget: null,
        detail: "changed copy (invalid file set)",
      };
    }
  }
  for (const [key, recorded] of Object.entries(manifest.files)) {
    let actual;
    try {
      actual = hashFile(installedPathForKey(dir, key));
    } catch {
      return {
        name,
        kind: "dir",
        state: "foreign",
        linkTarget: null,
        detail: `changed copy (unreadable ${key})`,
      };
    }
    if (actual !== recorded) {
      return {
        name,
        kind: "dir",
        state: "foreign",
        linkTarget: null,
        detail: `changed copy (content differs: ${key})`,
      };
    }
  }
  const expected =
    manifest.schema === T_JIRA_MANIFEST_SCHEMA
      ? fresh
      : buildExpectedManifest(fresh);
  const keys = Object.keys(expected);
  if (
    keys.length > 0 &&
    keys.every((k) => manifest.files?.[k] === expected[k]) &&
    Object.keys(manifest.files).length === keys.length
  ) {
    return {
      name,
      kind: "dir",
      state: "copy-current",
      model: "copy",
      linkTarget: null,
      detail: "managed copy, manifest current",
    };
  }
  return {
    name,
    kind: "dir",
    state: "copy-stale",
    model: "copy",
    linkTarget: null,
    manifest: manifest.files,
    detail: "managed copy, stale for this revision",
  };
}

// Overall verdict over one skills dir. state is one of: missing,
// current, stale-managed, partial-install, ownership-conflict.
// Uniform model is required for current/stale-managed: a mix of proven
// junctions and copies in one dir is ambiguous and refuses.
export function assessAllSkills({ skillsDir, checkout, fresh, names }) {
  const perSkill = names.map((name) =>
    assessSkillEntry({ skillsDir, name, checkout, fresh })
  );
  const states = new Set(perSkill.map((s) => s.state));
  if (perSkill.every((s) => s.state === "missing")) {
    return {
      state: "missing",
      names,
      fresh,
      perSkill,
      model: null,
      detail: "no skills installed",
    };
  }
  const foreign = perSkill.find((s) => s.state === "foreign");
  if (foreign) {
    return {
      state: "ownership-conflict",
      names,
      fresh,
      perSkill,
      model: null,
      detail: `${foreign.name}: ${foreign.detail}`,
    };
  }
  const models = new Set(perSkill.filter((s) => s.model).map((s) => s.model));
  if (models.size > 1) {
    return {
      state: "ownership-conflict",
      names,
      fresh,
      perSkill,
      model: null,
      detail:
        "mixed install models (junction + copy); clear one model manually",
    };
  }
  const model = models.size === 1 ? [...models][0] : null;
  if (perSkill.some((s) => s.state === "missing")) {
    return {
      state: "partial-install",
      names,
      fresh,
      perSkill,
      model,
      detail: "some skills installed, some missing",
    };
  }
  if (
    perSkill.every(
      (s) => s.state === "junction-current" || s.state === "copy-current"
    )
  ) {
    return {
      state: "current",
      names,
      fresh,
      perSkill,
      model,
      detail: "all skills current",
    };
  }
  return {
    state: "stale-managed",
    names,
    fresh,
    perSkill,
    model,
    detail: "managed install, stale for this revision",
  };
}
