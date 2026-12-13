// Execute only the post-update checkout's narrow worker handoff route.
import { spawnSync } from "node:child_process";
import { join } from "node:path";
import { HANDOFF_TOKEN, verifiedHandoff } from "./worker-handoff-contract.mjs";

export function handoffToken(opts, host, isLatest, usage) {
  const token = opts["--worker-handoff"];
  if (
    token !== undefined &&
    (host !== "lenovo" || !isLatest || !HANDOFF_TOKEN.test(token))
  )
    usage("--worker-handoff requires latest Lenovo and a 32-hex token");
  return token;
}

export function applyWorkerHandoff(
  checkout,
  target,
  token,
  mode,
  run = spawnSync
) {
  const r = run(
    "python",
    [
      join(checkout, "scripts/lenovo_worker/rollout_handoff.py"),
      "schedule",
      "--token",
      token,
      "--sha",
      target,
      "--mode",
      mode,
    ],
    { cwd: checkout, encoding: "utf8", timeout: 240000 }
  );
  let evidence;
  try {
    evidence = JSON.parse(r.stdout);
  } catch {
    return { state: "refused", reason: "worker-handoff-unavailable" };
  }
  if (r.status === 0 && verifiedHandoff(evidence, { target, checkout, token }))
    return evidence;
  // Preserve partial observations, never raw subprocess diagnostics.
  if (evidence?.schema === "lenovo-worker-handoff/1")
    return {
      ...evidence,
      state: "partial",
      reason: evidence.reason ?? "worker-handoff-unverified",
    };
  return { state: "refused", reason: "worker-handoff-unavailable" };
}
