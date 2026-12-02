import { randomBytes } from "node:crypto";
import {
  existsSync,
  lstatSync,
  mkdirSync,
  renameSync,
  rmdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import {
  assessLegacyEntry,
  assessLegacyProfile,
  isSubpathOrEqual,
  loadLegacyHistory,
  LEGACY_RETIREMENT_SCHEMA,
} from "./legacy-cli-jira-assessment.mjs";

export function readLegacyRollback(entries, skillsDir, stat = lstatSync) {
  const presence = (path) => {
    try {
      stat(path);
      return true;
    } catch (error) {
      return error.code === "ENOENT" ? false : null;
    }
  };
  const retired = [],
    rolledBack = [],
    rollbackFailed = [];
  for (const entry of entries) {
    const archived = presence(entry.archivePath);
    if (archived === false && presence(join(skillsDir, entry.name)) === true) {
      rolledBack.push(entry);
    } else {
      rollbackFailed.push(entry);
      if (archived === true) retired.push(entry);
    }
  }
  return { retired, rolledBack, rollbackFailed };
}

function pathExists(p) {
  try {
    lstatSync(p);
    return true;
  } catch (error) {
    if (error?.code === "ENOENT") return false;
    throw error;
  }
}

function resolveArchiveRunDir(skillsDir, retireDir, names = []) {
  const dir = resolve(skillsDir);
  const runId = `${new Date().toISOString().replace(/[:.]/g, "-")}-${randomBytes(4).toString("hex")}`;
  if (!retireDir) {
    return join(dirname(dir), ".t-jira-retired-legacy", runId);
  }
  const requested = resolve(retireDir);
  if (isSubpathOrEqual(requested, dir)) {
    throw new Error(
      `retire directory must be outside discovery skillsDir: ${requested}`
    );
  }
  if (
    pathExists(join(requested, "retirement-manifest.json")) ||
    names.some((n) => pathExists(join(requested, n)))
  ) {
    return join(requested, runId);
  }
  return requested;
}

export function retireOwnedLegacyEntries({
  skillsDir,
  checkout = null,
  legacyRevision = null,
  extraRevision = null,
  retireDir = null,
  assessed = null,
} = {}) {
  const dir = resolve(skillsDir);
  const plan =
    assessed ??
    assessLegacyProfile({
      skillsDir: dir,
      checkout,
      legacyRevision,
      extraRevision,
    });
  if (plan.toRetire.length === 0 || !existsSync(dir)) {
    return {
      archiveDir: null,
      retired: [],
      preserved: plan.toPreserve,
      missing: plan.missing,
      entries: plan.entries,
      rollback: () => {},
    };
  }

  const history = loadLegacyHistory();
  const archiveDir = resolveArchiveRunDir(
    dir,
    retireDir,
    plan.toRetire.map((e) => e.name)
  );
  if (isSubpathOrEqual(archiveDir, dir)) {
    throw new Error(
      `retire directory must be outside discovery skillsDir: ${archiveDir}`
    );
  }

  const moved = [];
  const rollbackMoved = () => {
    for (let i = moved.length - 1; i >= 0; i -= 1) {
      const item = moved[i];
      if (pathExists(item.archivePath) && !pathExists(item.originalPath)) {
        renameSync(item.archivePath, item.originalPath);
      }
    }
    try {
      rmSync(join(archiveDir, "retirement-manifest.json"), { force: true });
      rmdirSync(archiveDir);
    } catch {
      // leave if non-empty
    }
  };

  mkdirSync(archiveDir, { recursive: true });
  try {
    for (const item of plan.toRetire) {
      const recheck = assessLegacyEntry({
        skillsDir: dir,
        name: item.name,
        checkout,
        legacyRevision,
        extraRevision,
        history,
      });
      if (
        recheck.action !== "retire" ||
        recheck.fingerprint !== item.fingerprint
      ) {
        throw new Error(
          `legacy ownership changed at mutation point for ${item.name}: ${recheck.detail}`
        );
      }
      const src = join(dir, item.name);
      const dst = join(archiveDir, item.name);
      renameSync(src, dst);
      moved.push({
        name: item.name,
        state: recheck.state,
        kind: recheck.kind,
        originalPath: src,
        archivePath: dst,
        linkTarget: recheck.linkTarget ?? null,
      });
    }
    writeFileSync(
      join(archiveDir, "retirement-manifest.json"),
      `${JSON.stringify(
        {
          schema: LEGACY_RETIREMENT_SCHEMA,
          retiredAt: new Date().toISOString(),
          skillsDir: dir,
          checkout: checkout ? resolve(checkout) : null,
          legacyRevision,
          retired: moved,
        },
        null,
        2
      )}\n`,
      "utf8"
    );
  } catch (error) {
    rollbackMoved();
    throw error;
  }

  return {
    archiveDir,
    retired: moved,
    preserved: plan.toPreserve,
    missing: plan.missing,
    entries: plan.entries,
    rollback: rollbackMoved,
  };
}
