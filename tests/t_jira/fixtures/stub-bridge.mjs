#!/usr/bin/env node
// Deterministic signed-bridge double for t-jira route tests.
// Reads one helper request on stdin, records it, and prints one canned response.
import { appendFileSync } from "node:fs";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const request = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const logical = (request.parts ?? []).map((part) =>
  typeof part === "string"
    ? part
    : (request.env?.[part.env] ?? `missing:${part.env}`)
);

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

const byAction =
  request.action === "fetch"
    ? process.env.STUB_FETCH_RESPONSE
    : process.env.STUB_RUN_RESPONSE;
const raw =
  byAction ??
  process.env.STUB_RESPONSE ??
  '{"exit":2,"body":{"ok":false,"error":{"code":"stub_missing","message":"STUB_RESPONSE is required"}}}';
const canned = JSON.parse(
  JSON.stringify(JSON.parse(raw))
    .split("__JOB_ID__")
    .join(request.job_id ?? "")
);
process.stdout.write(JSON.stringify(canned.body) + "\n");
process.exit(canned.exit ?? 0);
