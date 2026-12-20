#!/usr/bin/env node
// Deterministic signed-bridge double for diagnostic probe tests.
// Reads one helper request on stdin, records it, and returns the response
// selected by action (run/fetch) and logical Jira command from STUB_ROUTES_FILE.
import { appendFileSync, readFileSync } from "node:fs";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const logical = (request.parts ?? []).map((part) =>
  typeof part === "string"
    ? part
    : (request.env?.[part.env] ?? `missing:${part.env}`)
);
const command = logical[1] ?? null;

if (process.env.STUB_LOG) {
  appendFileSync(
    process.env.STUB_LOG,
    JSON.stringify({
      action: request.action,
      job_id: request.job_id ?? null,
      queue_dir: request.queue_dir ?? null,
      cwd: request.cwd ?? null,
      logical,
      env: request.env ?? {},
      has_parts: Array.isArray(request.parts),
      parts_has_env:
        Array.isArray(request.parts) &&
        request.parts.some((part) => typeof part === "object"),
    }) + "\n"
  );
}

const routes = JSON.parse(
  readFileSync(process.env.STUB_ROUTES_FILE, "utf8")
);
const actionKey = request.action === "fetch" ? "fetch" : "run";
const selected =
  routes?.[actionKey]?.[command] ??
  routes?.[actionKey]?.default ??
  routes?.default ?? {
    exit: 2,
    body: {
      ok: false,
      error: { code: "stub_missing", message: "No stub route configured" },
    },
  };
const canned = JSON.parse(
  JSON.stringify(selected)
    .split("__JOB_ID__")
    .join(request.job_id ?? "")
);
process.stdout.write(JSON.stringify(canned.body) + "\n");
process.exit(canned.exit ?? 0);
