// Receipt contract for the explicitly requested Lenovo handoff.
import { isAbsolute, resolve } from "node:path";

export const HANDOFF_TOKEN = /^[0-9a-f]{32}$/;
const NAMES = [
  "1 - Start Worker.lnk",
  "2 - Stop Worker.lnk",
  "3 - Queue Status.lnk",
];

export function requestedHandoff(command) {
  if (!command.includes("--worker-handoff")) return null;
  const match = command.match(/ '--worker-handoff' '([0-9a-f]{32})'"$/);
  if (!match || command.split("--worker-handoff").length !== 2)
    throw new Error("worker-handoff-command-invalid");
  return match[1];
}

function samePath(a, b) {
  if (
    typeof a !== "string" ||
    typeof b !== "string" ||
    !isAbsolute(a) ||
    !isAbsolute(b)
  )
    return false;
  const norm = (p) =>
    process.platform === "win32" ? resolve(p).toLowerCase() : resolve(p);
  return norm(a) === norm(b);
}

export function verifiedHandoff(
  evidence,
  { target, checkout, token, jobId } = {}
) {
  const marker = evidence?.marker;
  const shortcuts = evidence?.shortcuts;
  const restart = evidence?.restart;
  if (
    evidence?.schema !== "lenovo-worker-handoff/1" ||
    evidence.state !== "scheduled" ||
    !HANDOFF_TOKEN.test(evidence.token ?? "") ||
    !HANDOFF_TOKEN.test(evidence.jobId ?? "") ||
    evidence.targetSha !== target ||
    (token !== undefined && evidence.token !== token) ||
    (jobId !== undefined && evidence.jobId !== jobId) ||
    marker?.state !== "verified" ||
    marker.head !== target ||
    !samePath(marker.checkout, checkout) ||
    typeof marker.path !== "string" ||
    !isAbsolute(marker.path) ||
    shortcuts?.schema !== "lenovo-worker-shortcuts/1" ||
    shortcuts.state !== "verified" ||
    !["created", "updated", "unchanged", "deleted"].every(
      (key) =>
        Array.isArray(shortcuts[key]) &&
        shortcuts[key].every((v) => typeof v === "string")
    ) ||
    restart?.state !== "scheduled" ||
    restart.taskName !== "task-runner-worker-restart-" + evidence.token ||
    !Number.isSafeInteger(restart.notBefore) ||
    !Number.isSafeInteger(restart.expiresAt) ||
    restart.expiresAt - restart.notBefore !== 20
  )
    return false;
  const actual = [
    ...shortcuts.created,
    ...shortcuts.updated,
    ...shortcuts.unchanged,
  ].sort();
  return JSON.stringify(actual) === JSON.stringify([...NAMES].sort());
}
