#!/usr/bin/env node
// One-host rollout: authenticated fetch, ff-only/pinned checkout, ownership
// preflight and final readback. See docs/two-host-rollout.md.
import { createHash } from "node:crypto";
import { execFileSync, spawnSync } from "node:child_process";
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  HOST_SCHEMA,
  assertNoSecrets,
  decideUpdate,
  parseHostLabel,
} from "./lib.mjs";
import {
  LEGACY_RUNTIME_FILES,
  LEGACY_SKILL_NAMES,
  assessAllSkills,
  buildExpectedManifest,
  collectTJiraSources,
  isTJiraTree,
  tJiraPackageBytes,
  resolveSkillPolicy,
} from "./skills-assess.mjs";
import {
  formatLegacyResult,
  readLegacyRollback,
  retireOwnedLegacyEntries,
} from "../legacy-cli-jira-migration.mjs";

import {
  applyWorkerHandoff,
  handoffToken,
  pinLenovoRevisionMarker,
  sameLocalPath,
  workerRevisionMarkerPath,
} from "./worker-handoff.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, "..", "..");
const installer = join(repoRoot, "scripts", "install-cli-jira-skills.mjs");

function usage(message) {
  process.stderr.write(`two-host-rollout apply-host: ${message}\n`);
  process.stderr.write(
    "usage: apply-host.mjs --checkout <dir> --target-sha <sha> --is-latest true|false --skills-dir <dir> --receipt <file> [--origin-ref refs/remotes/origin/main] [--host-label dell|lenovo|unknown] [--worker-handoff <32hex>]\n"
  );
  process.exit(2);
}

function parse(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    if (key === "--defer-revision-marker") {
      out[key] = true;
      continue;
    }
    const value = argv[i + 1];
    if (
      ![
        "--checkout",
        "--target-sha",
        "--is-latest",
        "--skills-dir",
        "--receipt",
        "--origin-ref",
        "--host-label",
        "--worker-handoff",
      ].includes(key)
    ) {
      usage(`unknown argument: ${key}`);
    }
    if (value === undefined || value.startsWith("--"))
      usage(`${key} requires a value`);
    out[key] = value;
    i += 1;
  }
  for (const key of [
    "--checkout",
    "--target-sha",
    "--is-latest",
    "--skills-dir",
    "--receipt",
  ]) {
    if (out[key] === undefined) usage(`${key} is required`);
  }
  return out;
}

const opts = parse(process.argv.slice(2));
const checkout = resolve(opts["--checkout"]);
const skillsDir = resolve(opts["--skills-dir"]);
const receiptPath = resolve(opts["--receipt"]);
const originRef = opts["--origin-ref"] ?? "refs/remotes/origin/main";
let hostLabel;
try {
  hostLabel = parseHostLabel(opts["--host-label"]);
} catch (error) {
  usage(error.message);
}
const isLatest =
  opts["--is-latest"] === "true"
    ? true
    : opts["--is-latest"] === "false"
      ? false
      : usage("--is-latest must be true|false");
const target = String(opts["--target-sha"]).toLowerCase();

for (const [label, value] of [
  ["--checkout", checkout],
  ["--skills-dir", skillsDir],
]) {
  if (!isAbsolute(value)) usage(`${label} must be absolute`);
}
try {
  assertNoSecrets("argv", process.argv.slice(2).join(" "));
} catch (error) {
  usage(error.message);
}

const restartToken = handoffToken(opts, hostLabel, isLatest, usage);
try {
  if (lstatSync(receiptPath).isSymbolicLink()) {
    usage("--receipt must not be a symbolic link");
  }
} catch (err) {
  if (err?.code !== "ENOENT") throw err;
}
if (sameLocalPath(receiptPath, workerRevisionMarkerPath(checkout))) {
  usage("--receipt must not match the worker revision marker path");
}

const receipt = {
  schema: HOST_SCHEMA,
  verdict: null,
  reason: null,
  detail: "",
  host: hostLabel,
  checkout,
  targetSha: target,
  isLatest,
  branch: null,
  head: null,
  originMain: null,
  clean: null,
  skills: { dir: skillsDir, state: null, files: [] },
  nextAction: null,
};
let legacyResult = null;

function git(args) {
  return execFileSync("git", args, { cwd: checkout, encoding: "utf8" }).trim();
}

function gitBytes(args) {
  return execFileSync("git", args, { cwd: checkout });
}

function refreshGitReadback() {
  try {
    receipt.branch = (() => {
      try {
        return git(["symbolic-ref", "--short", "HEAD"]);
      } catch {
        return "detached";
      }
    })();
  } catch {
    receipt.branch = "detached";
  }
  try {
    receipt.head = git(["rev-parse", "--verify", "HEAD"]).toLowerCase();
  } catch {
    /* keep previous head on read failure */
  }
  try {
    receipt.clean = git(["status", "--porcelain"]) === "";
  } catch {
    /* keep previous clean flag */
  }
  try {
    receipt.originMain = git([
      "rev-parse",
      "--verify",
      originRef,
    ]).toLowerCase();
  } catch {
    /* keep previous originMain */
  }
}

function finishWithFreshReadback(code, verdict, reason, detail = "") {
  refreshGitReadback();
  finish(
    code,
    verdict,
    reason,
    `${detail}; branch=${receipt.branch} head=${receipt.head} clean=${receipt.clean}`.slice(
      0,
      400
    )
  );
}

function finish(code, verdict, reason, detail = "") {
  if (verdict === "refused" && legacyResult) {
    let rollbackError = null;
    try {
      legacyResult.rollback();
    } catch (error) {
      rollbackError = error.message;
    }
    const formatted = formatLegacyResult(legacyResult);
    const readback = readLegacyRollback(formatted.retired, skillsDir);
    const { rollbackFailed } = readback;
    receipt.legacyMigration = {
      ...formatted,
      archiveDir: rollbackFailed.length ? formatted.archiveDir : null,
      ...readback,
    };
    if (rollbackError || rollbackFailed.length) {
      detail = `legacy rollback failed: ${rollbackError ?? rollbackFailed.map((item) => item.name).join(",")}; ${detail}`;
    }
    legacyResult = null;
  }
  receipt.verdict = verdict;
  receipt.reason = reason;
  receipt.detail = String(detail).slice(0, 400);
  receipt.nextAction =
    {
      updated:
        "both host receipts verify against the same target; see docs/two-host-rollout.md",
      "already-current": "no change; rerun is safe",
      "dirty-checkout":
        "commit or stash local changes, then rerun the same revision",
      diverged:
        "rebase local commits onto the published revision or pick that revision explicitly; never force",
      "wrong-branch":
        "move to main (latest) or rerun with --is-latest false for a pinned revision",
      "revision-mismatch":
        "rerun with the verified origin/main SHA, not a guessed one",
      "ownership-conflict":
        "remove only foreign or stale skill dirs manually, then rerun; nothing was overwritten",
      "partial-install":
        "complete the interrupted install manually or clear the skills dir, then rerun",
      "install-failed":
        "read installer stderr, fix the runtime checkout, then rerun",
      "git-failed": "fix the checkout and rerun the same revision",
    }[reason] ?? "stop and reconcile before any retry";
  assertNoSecrets("receipt", JSON.stringify(receipt));
  mkdirSync(dirname(receiptPath), { recursive: true });
  writeFileSync(receiptPath, `${JSON.stringify(receipt, null, 2)}\n`);
  console.log(JSON.stringify(receipt));
  process.exit(code);
}

let tJiraTarget = false;
let tJiraSources = {};

function freshHashes(isTJira = tJiraTarget, sources = tJiraSources) {
  if (isTJira) {
    const hashes = {};
    for (const [name, relative] of Object.entries(sources)) {
      hashes[name] = createHash("sha256")
        .update(tJiraPackageBytes(readFileSync(join(checkout, relative))))
        .digest("hex");
    }
    return hashes;
  }
  const hashes = {};
  for (const relative of LEGACY_RUNTIME_FILES) {
    hashes[relative] = createHash("sha256")
      .update(readFileSync(join(checkout, relative)))
      .digest("hex");
  }
  return hashes;
}

function targetHashes() {
  if (tJiraTarget) {
    const hashes = {};
    for (const [name, relative] of Object.entries(tJiraSources)) {
      hashes[name] = createHash("sha256")
        .update(tJiraPackageBytes(gitBytes(["show", `${target}:${relative}`])))
        .digest("hex");
    }
    return hashes;
  }
  const hashes = {};
  for (const relative of LEGACY_RUNTIME_FILES) {
    let bytes;
    try {
      bytes = gitBytes(["show", `${target}:${relative}`]);
    } catch {
      throw new Error(`target is missing runtime file: ${relative}`);
    }
    hashes[relative] = createHash("sha256").update(bytes).digest("hex");
  }
  return hashes;
}

function assessSkills(fresh, isTJira = tJiraTarget) {
  return assessAllSkills({
    skillsDir,
    checkout,
    fresh,
    names: isTJira ? ["t-jira"] : LEGACY_SKILL_NAMES,
  });
}

let branch = null;
let head = null;
let originMain = null;
let clean = null;
let ancestorOk = false;
try {
  try {
    branch = git(["symbolic-ref", "--short", "HEAD"]);
  } catch {
    branch = null;
  }
  head = git(["rev-parse", "--verify", "HEAD"]).toLowerCase();
  originMain = git(["rev-parse", "--verify", originRef]).toLowerCase();
  clean = git(["status", "--porcelain"]) === "";
  try {
    execFileSync("git", ["merge-base", "--is-ancestor", head, target], {
      cwd: checkout,
    });
    ancestorOk = true;
  } catch {
    ancestorOk = head === target;
  }
} catch (error) {
  finish(1, "refused", "git-failed", error.message);
}
// Freshness is enforced here by an authenticated fetch, never by trusting
// the caller flag alone: when latest is requested the local origin/main ref
// is refreshed from origin first, then target must equal the fetched tip.
if (isLatest) {
  try {
    execFileSync("git", ["fetch", "-q", "origin"], {
      cwd: checkout,
      encoding: "utf8",
    });
  } catch (error) {
    finish(1, "refused", "git-failed", `fetch origin failed: ${error.message}`);
  }
  try {
    originMain = git(["rev-parse", "--verify", originRef]).toLowerCase();
  } catch (error) {
    finish(1, "refused", "git-failed", error.message);
  }
  // The target object may have arrived only via this fetch: recompute
  // ancestry after the fetch instead of trusting the pre-fetch probe.
  try {
    execFileSync("git", ["merge-base", "--is-ancestor", head, target], {
      cwd: checkout,
    });
    ancestorOk = true;
  } catch {
    ancestorOk = head === target;
  }
}
receipt.branch = branch ?? "detached";
receipt.head = head;
receipt.originMain = originMain;
receipt.clean = clean;

// Target must carry the runtime: read the target blobs without touching the
// checkout. A target missing runtime refuses before any mutation.
let targetPolicy;
try {
  const paths = git(["ls-tree", "-r", "--name-only", target])
    .split("\n")
    .filter(Boolean);
  tJiraTarget = isTJiraTree(paths);
  targetPolicy = resolveSkillPolicy({ isTJira: tJiraTarget, hostLabel });
  if (targetPolicy.required) {
    if (tJiraTarget) {
      tJiraSources = collectTJiraSources(paths, { requireEntry: true });
    }
    targetHashes();
  }
} catch (error) {
  finish(1, "refused", "git-failed", error.message);
}

// Preflight ownership against the current checkout BEFORE any mutation.
// Foreign (no manifest, foreign link, changed copy, mixed models) or
// partially installed skills refuse here with the checkout untouched.
// Managed junctions into this checkout pass: they follow the checkout
// across revisions with no reinstall. Managed copies current for the old
// runtime pass; their update for the new target happens post-mutation
// through the compatible reinstall route. Hashes come from the working
// tree (the same bytes the installer hashes), so CRLF-normalized
// checkouts do not false-positive: a skill current for the old runtime
// but stale for the new target passes here and is caught by the
// post-mutation revalidation with the new HEAD visible. Missing skills
// proceed to mutation then install.
let currentFresh = null;
let currentTJira = false;
let currentPolicy;
try {
  const paths = git(["ls-tree", "-r", "--name-only", head])
    .split("\n")
    .filter(Boolean);
  currentTJira = isTJiraTree(paths);
  currentPolicy = resolveSkillPolicy({ isTJira: currentTJira, hostLabel });
  if (currentPolicy.required) {
    const sources = currentTJira
      ? collectTJiraSources(paths, { requireEntry: false })
      : undefined;
    currentFresh = freshHashes(currentTJira, sources);
  }
} catch {
  finish(1, "refused", "git-failed", "runtime incomplete before update");
}
if (tJiraTarget) {
  if (targetPolicy.required) {
    const tPreflight = assessSkills(
      currentTJira ? currentFresh : targetHashes(),
      true
    );
    if (
      ["ownership-conflict", "partial-install", "stale-managed"].includes(
        tPreflight.state
      )
    ) {
      finish(
        1,
        "refused",
        tPreflight.state === "stale-managed"
          ? "ownership-conflict"
          : tPreflight.state,
        `${tPreflight.detail ?? "skills dir is not managed"}; branch=${branch ?? "detached"} head=${head} clean=${clean} (no checkout change)`
      );
    }
  }
} else if (currentPolicy.required) {
  const preflight = assessSkills(currentFresh, currentTJira);
  if (
    ["ownership-conflict", "partial-install", "stale-managed"].includes(
      preflight.state
    )
  ) {
    finish(
      1,
      "refused",
      preflight.state === "stale-managed"
        ? "ownership-conflict"
        : preflight.state,
      `${preflight.detail ?? "skills dir is not managed"}; branch=${branch ?? "detached"} head=${head} clean=${clean} (no checkout change)`
    );
  }
}

const plan = decideUpdate({
  branch,
  head,
  originMain,
  target,
  dirty: !clean,
  isLatest,
  ancestorOk,
});
if (!plan.ok)
  finish(
    1,
    "refused",
    plan.reason,
    `${plan.detail}; branch=${branch ?? "detached"} head=${head} clean=${clean}`
  );

try {
  if (plan.action === "fast-forward") {
    execFileSync("git", ["merge", "--ff-only", target], {
      cwd: checkout,
      encoding: "utf8",
    });
  } else if (plan.action === "checkout-main-ff") {
    execFileSync("git", ["checkout", "-q", "main"], {
      cwd: checkout,
      encoding: "utf8",
    });
    execFileSync("git", ["merge", "--ff-only", target], {
      cwd: checkout,
      encoding: "utf8",
    });
  } else if (plan.action === "checkout-detached") {
    execFileSync("git", ["checkout", "-q", "--detach", target], {
      cwd: checkout,
      encoding: "utf8",
    });
  }
} catch (error) {
  // A failed mutation may still have moved HEAD (e.g. checkout-main-ff
  // checked out main before merge failed): report the actual readback,
  // never a destructive reset.
  finishWithFreshReadback(
    1,
    "refused",
    isLatest ? "diverged" : "git-failed",
    String(error.message).slice(0, 300)
  );
}

// Revalidate immediately after the checkout mutation: the target runtime
// may differ from the pre-mutation checkout. When moving to t-jira,
// owned legacy entries are retired outside discovery with mutation-point
// recheck before installing t-jira (and rolled back if install fails).
function manifestsEqual(a, b) {
  const left = a ?? {};
  const right = b ?? {};
  const keys = Object.keys(left);
  return (
    keys.length === Object.keys(right).length &&
    keys.every((k) => left[k] === right[k])
  );
}
try {
  if (tJiraTarget) {
    try {
      legacyResult = retireOwnedLegacyEntries({
        skillsDir,
        checkout,
        extraRevision: !currentTJira ? head : null,
      });
      receipt.legacyMigration = formatLegacyResult(legacyResult);
    } catch (error) {
      finishWithFreshReadback(
        1,
        "refused",
        "ownership-conflict",
        error.message
      );
    }
  }
  if (targetPolicy.required) {
    let postFresh;
    try {
      postFresh = freshHashes();
    } catch {
      finishWithFreshReadback(
        1,
        "refused",
        "git-failed",
        "runtime incomplete after update"
      );
    }
    const postCheck = assessSkills(postFresh);
    if (
      postCheck.state === "ownership-conflict" ||
      postCheck.state === "partial-install" ||
      postCheck.state === "runtime-incomplete"
    ) {
      finishWithFreshReadback(
        1,
        "refused",
        postCheck.state === "runtime-incomplete"
          ? "git-failed"
          : postCheck.state,
        postCheck.detail ?? "skills dir is not managed"
      );
    }
    let reinstalledStale = false;
    if (postCheck.state === "stale-managed") {
      if (plan.action === "already-current" || postCheck.model !== "copy") {
        finishWithFreshReadback(
          1,
          "refused",
          "ownership-conflict",
          `${postCheck.detail ?? "skills dir is not managed"} (clear stale dirs manually, then rerun; nothing was overwritten)`
        );
      }
      const oldExpected = currentFresh
        ? currentTJira
          ? currentFresh
          : buildExpectedManifest(currentFresh)
        : null;
      const proven =
        oldExpected !== null &&
        (postCheck.perSkill ?? []).every(
          (s) =>
            s.state === "copy-stale" && manifestsEqual(s.manifest, oldExpected)
        );
      if (!proven) {
        finishWithFreshReadback(
          1,
          "refused",
          "ownership-conflict",
          `${postCheck.detail ?? "skills dir is not managed"} (ownership changed during update; nothing in skills dir was overwritten)`
        );
      }
      for (const s of postCheck.perSkill) {
        rmSync(join(skillsDir, s.name), { recursive: true, force: true });
      }
      reinstalledStale = true;
    }
    if (
      targetPolicy.install &&
      (postCheck.state === "missing" || reinstalledStale)
    ) {
      mkdirSync(skillsDir, { recursive: true });
      const args = [
        installer,
        "--target-root",
        skillsDir,
        "--runtime-root",
        checkout,
      ];
      if (tJiraTarget) args.push("--no-retire-legacy");
      const run = spawnSync(process.execPath, args, { encoding: "utf8" });
      if (run.status !== 0) {
        // The checkout already moved: surface the new HEAD, do not reset it away.
        finishWithFreshReadback(
          1,
          "refused",
          "install-failed",
          `${run.stderr ?? ""}${run.stdout ?? ""}`.slice(0, 300)
        );
      }
    }
  }
  const leftovers = existsSync(skillsDir)
    ? readdirSync(skillsDir).filter(
        (e) => e.includes(".install-") || e.endsWith(".bak")
      )
    : [];
  if (leftovers.length > 0)
    finishWithFreshReadback(
      1,
      "refused",
      "install-failed",
      `unverified staging or backup entries remain untouched: ${leftovers.join(",")}`
    );

  try {
    receipt.branch = git(["symbolic-ref", "--short", "HEAD"]);
  } catch {
    receipt.branch = "detached";
  }
  receipt.head = git(["rev-parse", "--verify", "HEAD"]).toLowerCase();
  receipt.clean = git(["status", "--porcelain"]) === "";
  receipt.originMain = git(["rev-parse", "--verify", originRef]).toLowerCase();
  if (
    isLatest &&
    (receipt.branch !== "main" ||
      receipt.head !== target ||
      receipt.originMain !== target ||
      !receipt.clean)
  ) {
    finish(
      1,
      "refused",
      "revision-mismatch",
      `after update: branch=${receipt.branch} head=${receipt.head} originMain=${receipt.originMain} clean=${receipt.clean}`
    );
  }
  if (!isLatest && (receipt.head !== target || !receipt.clean)) {
    finish(
      1,
      "refused",
      "revision-mismatch",
      `after update: branch=${receipt.branch} head=${receipt.head} clean=${receipt.clean}`
    );
  }
  if (targetPolicy.required) {
    let finalFresh;
    try {
      finalFresh = freshHashes();
    } catch {
      finish(1, "refused", "git-failed", "runtime incomplete after update");
    }
    const final = assessSkills(finalFresh);
    if (final.state !== "current")
      finishWithFreshReadback(
        1,
        "refused",
        "install-failed",
        `skills not current after install: ${final.state}`
      );
    receipt.skills = {
      dir: skillsDir,
      state: "current",
      model: final.model ?? "copy",
      files: targetPolicy.names,
    };
  } else {
    receipt.skills = {
      dir: skillsDir,
      state: "current",
      model: targetPolicy.modelHint ?? "none",
      files: [],
    };
  }
} catch (error) {
  finish(1, "refused", "git-failed", error.message);
}
const didUpdate =
  plan.action !== "already-current" || (legacyResult?.retired?.length ?? 0) > 0;
// The last step runs only for an explicitly signed latest Lenovo request.
if (restartToken) {
  // Skills are already verified; a handoff refusal must not undo their migration.
  legacyResult = null;
  receipt.workerHandoff = applyWorkerHandoff(
    checkout,
    target,
    restartToken,
    "single"
  );
  if (receipt.workerHandoff.state !== "scheduled")
    finishWithFreshReadback(
      1,
      "refused",
      "worker-handoff-failed",
      receipt.workerHandoff.reason
    );
} else if (
  hostLabel === "lenovo" &&
  isLatest &&
  !opts["--defer-revision-marker"]
) {
  // Skills are already verified; a marker refusal must not undo their migration.
  legacyResult = null;
  try {
    pinLenovoRevisionMarker(checkout, target);
  } catch (err) {
    finishWithFreshReadback(
      1,
      "refused",
      "revision-marker-failed",
      err instanceof Error ? err.message : String(err)
    );
  }
}
finish(
  0,
  didUpdate ? "updated" : "already-current",
  didUpdate ? "updated" : "already-current"
);
