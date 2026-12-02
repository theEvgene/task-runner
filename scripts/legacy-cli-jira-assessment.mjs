#!/usr/bin/env node
// Legacy ownership assessment and retirement are implemented in separate modules.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  existsSync,
  lstatSync,
  readdirSync,
  readFileSync,
  readlinkSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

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

export const LEGACY_RETIREMENT_SCHEMA = "t-jira-legacy-retirement/1";
export const LEGACY_MANIFEST_SCHEMA = "cli-jira-skill-runtime/1";

const here = dirname(fileURLToPath(import.meta.url));
const SKILLS_HISTORY_PATH = join(here, "legacy-cli-jira-skills-history.json");
const RUNTIME_HISTORY_PATH = join(here, "legacy-cli-jira-runtime-history.json");

let cachedHistory = null;
export function loadLegacyHistory() {
  if (cachedHistory) return cachedHistory;
  const skillsDoc = JSON.parse(readFileSync(SKILLS_HISTORY_PATH, "utf8"));
  const runtimeDoc = JSON.parse(readFileSync(RUNTIME_HISTORY_PATH, "utf8"));
  cachedHistory = {
    skills: skillsDoc.skills ?? {},
    runtime: runtimeDoc.files ?? {},
  };
  return cachedHistory;
}

function sha256Buffer(buffer) {
  return createHash("sha256").update(buffer).digest("hex");
}

function blobLineEndingHashes(buffer) {
  const raw = sha256Buffer(buffer);
  const text = buffer.toString("latin1");
  const lf = Buffer.from(text.replace(/\r\n/g, "\n"), "latin1");
  const crlf = Buffer.from(
    text.replace(/\r\n/g, "\n").replace(/\n/g, "\r\n"),
    "latin1"
  );
  return [...new Set([raw, sha256Buffer(lf), sha256Buffer(crlf)])];
}

function samePath(a, b) {
  const na = resolve(a);
  const nb = resolve(b);
  if (process.platform === "win32") {
    return na.toLowerCase() === nb.toLowerCase();
  }
  return na === nb;
}

export function isSubpathOrEqual(candidate, root) {
  const c = resolve(candidate);
  const r = resolve(root);
  if (samePath(c, r)) return true;
  const prefix =
    r.endsWith("\\") || r.endsWith("/")
      ? r
      : `${r}${process.platform === "win32" ? "\\" : "/"}`;
  if (process.platform === "win32") {
    return c.toLowerCase().startsWith(prefix.toLowerCase());
  }
  return c.startsWith(prefix);
}

function readLinkInfo(entryPath) {
  let st;
  try {
    st = lstatSync(entryPath);
  } catch (error) {
    if (error?.code === "ENOENT") return { exists: false };
    return { exists: true, unreadable: true };
  }
  if (st.isSymbolicLink()) {
    try {
      const raw = readlinkSync(entryPath);
      if (!raw) return { exists: true, isLink: true, target: null };
      return {
        exists: true,
        isLink: true,
        target: resolve(dirname(entryPath), String(raw)),
      };
    } catch {
      return { exists: true, isLink: true, target: null };
    }
  }
  return {
    exists: true,
    isLink: false,
    isDirectory: st.isDirectory(),
    isFile: st.isFile(),
  };
}

function gitText(checkout, args) {
  return execFileSync("git", args, {
    cwd: checkout,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "ignore"],
  }).trim();
}

function gitBuffer(checkout, args) {
  return execFileSync("git", args, {
    cwd: checkout,
    stdio: ["ignore", "pipe", "ignore"],
  });
}

function validGitRef(rev) {
  return (
    typeof rev === "string" && rev.trim() !== "" && !rev.trim().startsWith("-")
  );
}

function proveJunctionRevision({
  checkout,
  name,
  legacyRevision,
  extraRevision = null,
}) {
  const root = resolve(checkout);
  const inTree = (rev) => {
    if (!validGitRef(rev)) return false;
    try {
      const listed = gitText(root, [
        "ls-tree",
        "-r",
        "--name-only",
        rev.trim(),
        "--",
        `skills/${name}/SKILL.md`,
      ]);
      return listed.split(/\r?\n/).includes(`skills/${name}/SKILL.md`);
    } catch {
      return false;
    }
  };
  if (legacyRevision !== null && legacyRevision !== undefined) {
    return inTree(legacyRevision)
      ? { kind: "legacy-revision", revision: legacyRevision.trim() }
      : null;
  }
  if (extraRevision && inTree(extraRevision)) {
    return { kind: "legacy-revision", revision: extraRevision.trim() };
  }
  if (existsSync(join(root, "skills", name, "SKILL.md"))) {
    return { kind: "checkout-disk" };
  }
  try {
    const sha = gitText(root, [
      "log",
      "-n",
      "1",
      "--format=%H",
      "--",
      `skills/${name}/SKILL.md`,
    ]);
    if (/^[0-9a-f]{40,64}$/i.test(sha)) {
      return { kind: "git-history", revision: sha.toLowerCase() };
    }
  } catch {
    // shallow or non-git checkout; check t-jira replacement marker below
  }
  if (existsSync(join(root, "skills", "t-jira", "SKILL.md"))) {
    return { kind: "t-jira-checkout" };
  }
  try {
    const tJira = gitText(root, [
      "ls-tree",
      "-r",
      "--name-only",
      "HEAD",
      "--",
      "skills/t-jira/SKILL.md",
    ]);
    if (tJira.split(/\r?\n/).includes("skills/t-jira/SKILL.md")) {
      return { kind: "t-jira-checkout" };
    }
  } catch {
    // ignore
  }
  return null;
}

function readRevisionSkillVariant({ checkout, revision, name }) {
  if (!checkout || !validGitRef(revision)) return null;
  const root = resolve(checkout);
  const prefix = `skills/${name}/`;
  let listed;
  try {
    listed = gitText(root, [
      "ls-tree",
      "-r",
      "--name-only",
      revision.trim(),
      "--",
      `skills/${name}`,
    ]);
  } catch {
    return null;
  }
  const paths = listed
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter((s) => s.startsWith(prefix));
  if (!paths.includes(`${prefix}SKILL.md`)) return null;
  const variant = {};
  for (const repoRel of paths) {
    try {
      const buf = gitBuffer(root, ["show", `${revision.trim()}:${repoRel}`]);
      variant[repoRel.slice(prefix.length)] = blobLineEndingHashes(buf);
    } catch {
      return null;
    }
  }
  return variant;
}

function readCheckoutLegacySkillVariants({
  checkout,
  name,
  extraRevision = null,
}) {
  const variants = [];
  if (!checkout) return variants;
  const root = resolve(checkout);
  if (extraRevision) {
    const ev = readRevisionSkillVariant({
      checkout: root,
      revision: extraRevision,
      name,
    });
    if (ev) variants.push(ev);
  }
  const diskDir = join(root, "skills", name);
  if (existsSync(join(diskDir, "SKILL.md"))) {
    const collected = collectRegularTree(diskDir);
    if (collected.ok) {
      const variant = {};
      for (const [rel, rawHash] of Object.entries(collected.files)) {
        const buf = readFileSync(join(diskDir, rel));
        variant[rel] = [...new Set([rawHash, ...blobLineEndingHashes(buf)])];
      }
      variants.push(variant);
    }
  }
  try {
    const sha = gitText(root, [
      "log",
      "-n",
      "1",
      "--format=%H",
      "--",
      `skills/${name}/SKILL.md`,
    ]);
    if (/^[0-9a-f]{40,64}$/i.test(sha)) {
      const v = readRevisionSkillVariant({
        checkout: root,
        revision: sha,
        name,
      });
      if (v) variants.push(v);
    }
  } catch {
    // ignore
  }
  return variants;
}

function readRevisionRuntimeHashes({ checkout, revision, manifestKey }) {
  if (!checkout || !validGitRef(revision)) return null;
  const repoPath = manifestKey.startsWith("references/")
    ? manifestKey.replace(/^references\//, "docs/")
    : manifestKey;
  try {
    const buf = gitBuffer(resolve(checkout), [
      "show",
      `${revision.trim()}:${repoPath}`,
    ]);
    return blobLineEndingHashes(buf);
  } catch {
    return null;
  }
}

function collectRegularTree(rootDir) {
  const files = {};
  const dirs = [];
  function walk(dir, prefix = "") {
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return {
        ok: false,
        state: "unproven",
        detail: `unreadable directory: ${prefix || "."}`,
      };
    }
    for (const entry of entries) {
      const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
      const full = join(dir, entry.name);
      if (entry.isSymbolicLink()) {
        return {
          ok: false,
          state: "foreign",
          detail: `contains symlink/junction: ${rel}`,
        };
      }
      let st;
      try {
        st = lstatSync(full);
      } catch {
        return {
          ok: false,
          state: "unproven",
          detail: `unreadable entry: ${rel}`,
        };
      }
      if (st.isSymbolicLink()) {
        return {
          ok: false,
          state: "foreign",
          detail: `contains symlink/junction: ${rel}`,
        };
      }
      if (st.isDirectory()) {
        dirs.push(rel);
        const sub = walk(full, rel);
        if (!sub.ok) return sub;
      } else if (st.isFile()) {
        try {
          files[rel] = sha256Buffer(readFileSync(full));
        } catch {
          return {
            ok: false,
            state: "unproven",
            detail: `unreadable file: ${rel}`,
          };
        }
      } else {
        return {
          ok: false,
          state: "foreign",
          detail: `contains non-regular entry: ${rel}`,
        };
      }
    }
    return { ok: true };
  }
  const walked = walk(rootDir);
  if (!walked.ok) return walked;
  const fileDirs = new Set();
  for (const rel of Object.keys(files)) {
    const parts = rel.split("/");
    for (let i = 1; i < parts.length; i += 1) {
      fileDirs.add(parts.slice(0, i).join("/"));
    }
  }
  for (const d of dirs) {
    if (!fileDirs.has(d)) {
      return {
        ok: false,
        state: "modified",
        detail: `extra empty directory: ${d}`,
      };
    }
  }
  return { ok: true, files };
}

function computeCopyFingerprint(files) {
  const h = createHash("sha256");
  for (const key of Object.keys(files).sort()) {
    h.update(`${key}=${files[key]}\n`);
  }
  return `copy:${h.digest("hex")}`;
}

export function assessLegacyEntry({
  skillsDir,
  name,
  checkout = null,
  legacyRevision = null,
  extraRevision = null,
  history = loadLegacyHistory(),
}) {
  if (!LEGACY_SKILL_NAMES.includes(name)) {
    throw new Error(`not a legacy skill name: ${name}`);
  }
  const keep = (state, detail, kind = "dir", linkTarget = null) => ({
    name,
    kind,
    state,
    action: "preserve",
    linkTarget,
    detail,
  });
  const dir = resolve(skillsDir);
  const entryPath = join(dir, name);
  const info = readLinkInfo(entryPath);

  if (!info.exists) {
    return {
      name,
      kind: "missing",
      state: "missing",
      action: "none",
      linkTarget: null,
      detail: "not installed",
    };
  }
  if (info.unreadable) return keep("unproven", "unreadable entry", "unknown");

  if (info.isLink) {
    if (!info.target) return keep("unproven", "unreadable link target", "link");
    if (!checkout)
      return keep(
        "unproven",
        "no intended source checkout provided",
        "link",
        info.target
      );
    const expected = resolve(join(resolve(checkout), "skills", name));
    if (!samePath(info.target, expected)) {
      return keep(
        "foreign",
        `foreign link -> ${info.target}`,
        "link",
        info.target
      );
    }
    const evidence = proveJunctionRevision({
      checkout,
      name,
      legacyRevision,
      extraRevision,
    });
    if (!evidence) {
      return keep(
        "unproven",
        "junction target lacks legacy revision evidence",
        "link",
        info.target
      );
    }
    const fpTarget =
      process.platform === "win32" ? info.target.toLowerCase() : info.target;
    return {
      name,
      kind: "link",
      state: "owned-junction",
      action: "retire",
      linkTarget: info.target,
      evidence: evidence.kind,
      fingerprint: `link:${fpTarget}`,
      detail: `owned legacy link -> ${info.target}`,
    };
  }

  if (!info.isDirectory)
    return keep("foreign", "not a directory or managed link", "file");

  const collected = collectRegularTree(entryPath);
  if (!collected.ok) return keep(collected.state, collected.detail);

  const files = collected.files;
  if (!Object.hasOwn(files, "runtime-manifest.json"))
    return keep("foreign", "no managed manifest");

  let manifest;
  try {
    manifest = JSON.parse(
      readFileSync(join(entryPath, "runtime-manifest.json"), "utf8")
    );
  } catch {
    return keep("foreign", "unparsable runtime manifest");
  }
  if (
    !manifest ||
    typeof manifest !== "object" ||
    Array.isArray(manifest) ||
    manifest.schema !== LEGACY_MANIFEST_SCHEMA ||
    !manifest.files ||
    typeof manifest.files !== "object" ||
    Array.isArray(manifest.files)
  ) {
    return keep("foreign", "invalid or non-legacy manifest");
  }

  const manifestKeys = Object.keys(manifest.files).sort();
  if (
    manifestKeys.length === 0 ||
    !manifestKeys.includes("scripts/jira-protocol.mjs")
  ) {
    return keep("foreign", "incomplete runtime manifest");
  }

  for (const key of manifestKeys) {
    if (!Object.hasOwn(history.runtime, key))
      return keep("foreign", `unexpected manifest entry: ${key}`);
    const recorded = manifest.files[key];
    if (typeof recorded !== "string" || !/^[a-f0-9]{64}$/.test(recorded)) {
      return keep("foreign", `invalid manifest hash: ${key}`);
    }
    if (!Object.hasOwn(files, key))
      return keep("modified", `missing runtime payload: ${key}`);
    if (files[key] !== recorded)
      return keep("modified", `modified runtime payload: ${key}`);
    const allowedRuntime = new Set(history.runtime[key] ?? []);
    if (!allowedRuntime.has(recorded) && checkout) {
      if (legacyRevision) {
        for (const h of readRevisionRuntimeHashes({
          checkout,
          revision: legacyRevision,
          manifestKey: key,
        }) ?? []) {
          allowedRuntime.add(h);
        }
      } else {
        if (extraRevision) {
          for (const h of readRevisionRuntimeHashes({
            checkout,
            revision: extraRevision,
            manifestKey: key,
          }) ?? []) {
            allowedRuntime.add(h);
          }
        }
        try {
          const repoPath = key.startsWith("references/")
            ? key.replace(/^references\//, "docs/")
            : key;
          const shas = gitText(resolve(checkout), [
            "log",
            "-n",
            "5",
            "--format=%H",
            "--",
            repoPath,
          ])
            .split(/\r?\n/)
            .filter((s) => /^[0-9a-f]{40,64}$/i.test(s));
          for (const sha of shas) {
            for (const h of readRevisionRuntimeHashes({
              checkout,
              revision: sha,
              manifestKey: key,
            }) ?? []) {
              allowedRuntime.add(h);
            }
          }
        } catch {
          // ignore
        }
      }
    }
    if (!allowedRuntime.has(recorded))
      return keep("unproven", `unproven runtime payload: ${key}`);
  }

  const nonManifestFiles = Object.keys(files)
    .filter(
      (k) => k !== "runtime-manifest.json" && !Object.hasOwn(manifest.files, k)
    )
    .sort();

  let variants = [];
  if (legacyRevision !== null && legacyRevision !== undefined) {
    const revVariant = checkout
      ? readRevisionSkillVariant({ checkout, revision: legacyRevision, name })
      : null;
    if (!revVariant)
      return keep("unproven", "skill missing from trusted legacy revision");
    variants = [revVariant];
  } else {
    variants = [
      ...(history.skills[name] ?? []),
      ...readCheckoutLegacySkillVariants({ checkout, name, extraRevision }),
    ];
  }

  const knownShellKeys = new Set(variants.flatMap((v) => Object.keys(v)));
  const extraFiles = nonManifestFiles.filter((f) => !knownShellKeys.has(f));
  if (extraFiles.length > 0)
    return keep("modified", `extra file present: ${extraFiles.join(", ")}`);
  if (!nonManifestFiles.includes("SKILL.md"))
    return keep("modified", "missing skill file: SKILL.md");

  const matchingInventoryVariants = variants.filter((v) => {
    const vKeys = Object.keys(v).sort();
    return (
      vKeys.length === nonManifestFiles.length &&
      vKeys.every((k, idx) => k === nonManifestFiles[idx])
    );
  });
  if (matchingInventoryVariants.length === 0) {
    return keep("modified", "skill file inventory differs from legacy entry");
  }

  const matched = matchingInventoryVariants.some((v) =>
    nonManifestFiles.every((rel) => (v[rel] ?? []).includes(files[rel]))
  );
  if (!matched) {
    const differing = nonManifestFiles.filter(
      (rel) =>
        !matchingInventoryVariants.some((v) =>
          (v[rel] ?? []).includes(files[rel])
        )
    );
    return keep(
      "modified",
      `modified skill file: ${(differing.length > 0 ? differing : nonManifestFiles).join(", ")}`
    );
  }

  return {
    name,
    kind: "dir",
    state: "owned-copy",
    action: "retire",
    linkTarget: null,
    fileCount: Object.keys(files).length,
    fingerprint: computeCopyFingerprint(files),
    detail: "owned legacy copy (manifest and historical skill files verified)",
  };
}

export function assessLegacyProfile({
  skillsDir,
  checkout = null,
  legacyRevision = null,
  extraRevision = null,
} = {}) {
  const history = loadLegacyHistory();
  const entries = LEGACY_SKILL_NAMES.map((name) =>
    assessLegacyEntry({
      skillsDir,
      name,
      checkout,
      legacyRevision,
      extraRevision,
      history,
    })
  );
  return {
    skillsDir: resolve(skillsDir),
    entries,
    toRetire: entries.filter((e) => e.action === "retire"),
    toPreserve: entries.filter((e) => e.action === "preserve"),
    missing: entries.filter((e) => e.state === "missing").map((e) => e.name),
  };
}

export function formatLegacyPreview(plan) {
  return {
    preview: true,
    retire: plan.toRetire.map(({ name, state, kind, linkTarget, detail }) => ({
      name,
      state,
      kind,
      linkTarget,
      detail,
    })),
    preserve: plan.toPreserve.map(
      ({ name, state, kind, linkTarget, detail }) => ({
        name,
        state,
        kind,
        linkTarget,
        detail,
      })
    ),
    missing: plan.missing,
  };
}

export function formatLegacyResult(result) {
  return {
    preview: false,
    archiveDir: result.archiveDir,
    retired: result.retired.map(
      ({ name, state, kind, archivePath, linkTarget }) => ({
        name,
        state,
        kind,
        archivePath,
        linkTarget,
      })
    ),
    preserved: result.preserved.map(
      ({ name, state, kind, linkTarget, detail }) => ({
        name,
        state,
        kind,
        linkTarget,
        detail,
      })
    ),
    missing: result.missing,
  };
}
