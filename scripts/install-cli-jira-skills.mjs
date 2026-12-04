#!/usr/bin/env node
import { createHash, randomBytes } from "node:crypto";
import { existsSync } from "node:fs";
import {
  lstat,
  mkdir,
  readFile,
  readdir,
  rename,
  rm,
  writeFile,
} from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { tJiraPackageBytes } from "./two_host_rollout/skills-assess.mjs";
import {
  assessLegacyProfile,
  formatLegacyPreview,
  formatLegacyResult,
  retireOwnedLegacyEntries,
} from "./legacy-cli-jira-migration.mjs";

const repositoryRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const VALUE_FLAGS = new Set([
  "--target-root",
  "--runtime-root",
  "--legacy-checkout",
  "--legacy-revision",
  "--retire-dir",
]);
const BOOL_FLAGS = new Set(["--preview", "--dry-run", "--no-retire-legacy"]);

const args = process.argv.slice(2);
const values = {};
const flags = new Set();
for (let i = 0; i < args.length; i += 1) {
  const arg = args[i];
  if (BOOL_FLAGS.has(arg)) {
    flags.add(arg);
    continue;
  }
  if (
    !VALUE_FLAGS.has(arg) ||
    !args[i + 1] ||
    args[i + 1].startsWith("--") ||
    values[arg]
  ) {
    throw new Error(
      "usage: install-cli-jira-skills.mjs --target-root <skills-directory> [--runtime-root <task-runner-checkout>] [--legacy-checkout <dir>] [--legacy-revision <rev>] [--retire-dir <dir>] [--preview|--dry-run] [--no-retire-legacy]"
    );
  }
  values[arg] = args[i + 1];
  i += 1;
}
if (!values["--target-root"]) throw new Error("missing --target-root");

const target = resolve(values["--target-root"]);
const runtime = resolve(values["--runtime-root"] ?? repositoryRoot);
const legacyCheckout = resolve(values["--legacy-checkout"] ?? runtime);
const legacyRevision = values["--legacy-revision"] ?? null;
const retireDir = values["--retire-dir"]
  ? resolve(values["--retire-dir"])
  : null;
const preview = flags.has("--preview") || flags.has("--dry-run");
const skipRetire = flags.has("--no-retire-legacy");
const explicitLegacyOption = Boolean(
  values["--legacy-checkout"] ||
  values["--legacy-revision"] ||
  values["--retire-dir"]
);

const destination = join(target, "t-jira");
const pickSource = (rel) => join(runtime, rel);
const sources = {
  "SKILL.md": pickSource("skills/t-jira/SKILL.md"),
  "scripts/resolve.ps1": pickSource("skills/t-jira/scripts/resolve.ps1"),
};
for (const name of await readdir(join(runtime, "scripts"))) {
  if (/^t-jira.*\.mjs$/.test(name))
    sources[`scripts/${name}`] = join(runtime, "scripts", name);
}
for (const name of await readdir(join(runtime, "scripts/jira_protocol"))) {
  if (name.endsWith(".mjs")) {
    sources[`scripts/jira_protocol/${name}`] = join(
      runtime,
      "scripts/jira_protocol",
      name
    );
  }
}
if (!sources["scripts/t-jira.mjs"])
  throw new Error("missing scripts/t-jira.mjs");

// The Dell entry runs the signed transport from inside the installed skill:
// the bridge modules resolve relative to scripts/t-jira.mjs, and
// bridge_runner.py loads the signed queue from scripts/lan_bridge. Package
// exactly that closure so an installed launcher works from any cwd. A runtime
// that carries the signed queue but is missing part of the closure fails
// closed; a fixture runtime without the queue keeps the non-bridge package.
const BRIDGE_RUNTIME = [
  "scripts/t_jira/bridge-argv.mjs",
  "scripts/t_jira/bridge-client.mjs",
  "scripts/t_jira/bridge-config.mjs",
  "scripts/t_jira/bridge-route.mjs",
  "scripts/t_jira/bridge-state.mjs",
  "scripts/t_jira/bridge_runner.py",
  "scripts/lan_bridge/bridge_errors.py",
  "scripts/lan_bridge/file_queue.py",
  "scripts/lan_bridge/job_payload.py",
  "scripts/lan_bridge/lan_bridge.py",
  "scripts/lan_bridge/syntax.py",
  "scripts/dell_lan/shell_command.py",
];
if (existsSync(join(runtime, "scripts/lan_bridge/lan_bridge.py"))) {
  for (const relative of BRIDGE_RUNTIME) {
    if (!existsSync(join(runtime, relative)))
      throw new Error(`missing ${relative}`);
    sources[relative] = join(runtime, relative);
  }
}

const hash = async (path) =>
  createHash("sha256")
    .update(await readFile(path))
    .digest("hex");
const files = {};
const payload = new Map();
for (const name of Object.keys(sources).sort()) {
  const bytes = tJiraPackageBytes(await readFile(sources[name]));
  payload.set(name, bytes);
  files[name] = createHash("sha256").update(bytes).digest("hex");
}
const manifest = `${JSON.stringify({ schema: "t-jira-install/1", files }, null, 2)}\n`;

async function actualFiles(dir, prefix = "") {
  const result = [];
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const name = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory())
      result.push(...(await actualFiles(join(dir, entry.name), name)));
    else if (entry.isFile()) result.push(name);
    else throw new Error(`unknown destination entry: ${name}`);
  }
  return result.sort();
}

let present = false;
try {
  await lstat(destination);
  present = true;
} catch (error) {
  if (error.code !== "ENOENT") throw error;
}

let tJiraAction = "install";
let tJiraConflict = null;
if (present) {
  try {
    if (!(await lstat(destination)).isDirectory())
      throw new Error("not a directory");
    const actual = await actualFiles(destination);
    if (
      JSON.stringify(actual) !==
        JSON.stringify(
          [...Object.keys(files), "runtime-manifest.json"].sort()
        ) ||
      (await readFile(join(destination, "runtime-manifest.json"), "utf8")) !==
        manifest
    ) {
      throw new Error("manifest or file set differs");
    }
    for (const [name, digest] of Object.entries(files)) {
      if ((await hash(join(destination, name))) !== digest)
        throw new Error(`changed file: ${name}`);
    }
    tJiraAction = "unchanged";
  } catch (error) {
    tJiraAction = "conflict";
    tJiraConflict = error.message;
    if (!preview)
      throw new Error(
        `refusing unknown destination ${destination}: ${error.message}`
      );
  }
}

const legacyPlan = assessLegacyProfile({
  skillsDir: target,
  checkout: legacyCheckout,
  legacyRevision,
});

if (preview) {
  const previewBody = {
    preview: true,
    ok: tJiraAction !== "conflict",
    targetRoot: target,
    tJira: {
      destination,
      action: tJiraAction,
      ...(tJiraConflict ? { error: tJiraConflict } : {}),
    },
    legacyMigration: formatLegacyPreview(legacyPlan),
  };
  process.stdout.write(`${JSON.stringify(previewBody)}\n`);
  process.exit(tJiraAction === "conflict" ? 1 : 0);
}

await mkdir(target, { recursive: true });
const retirement = skipRetire
  ? {
      archiveDir: null,
      retired: [],
      preserved: legacyPlan.toPreserve,
      missing: legacyPlan.missing,
      rollback: () => {},
    }
  : retireOwnedLegacyEntries({
      skillsDir: target,
      checkout: legacyCheckout,
      legacyRevision,
      retireDir,
      assessed: legacyPlan,
    });

try {
  if (tJiraAction === "install") {
    const stage = join(
      target,
      `.t-jira.install-${randomBytes(8).toString("hex")}`
    );
    try {
      await mkdir(stage);
      for (const [name, bytes] of payload) {
        await mkdir(dirname(join(stage, name)), { recursive: true });
        await writeFile(join(stage, name), bytes);
      }
      await writeFile(join(stage, "runtime-manifest.json"), manifest);
      await rename(stage, destination);
    } catch (error) {
      await rm(stage, { recursive: true, force: true });
      throw error;
    }
  }
} catch (error) {
  retirement.rollback();
  throw error;
}

const output =
  tJiraAction === "install"
    ? { installed: [destination] }
    : { installed: [], unchanged: [destination] };

if (
  retirement.retired.length > 0 ||
  retirement.preserved.length > 0 ||
  explicitLegacyOption
) {
  output.legacyMigration = formatLegacyResult(retirement);
}

process.stdout.write(`${JSON.stringify(output)}\n`);
