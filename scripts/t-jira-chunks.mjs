import { randomUUID } from "node:crypto";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { redactSecrets } from "./jira_protocol/protocol.mjs";

const limit = 16000;
export async function saveLargeResult(root, result) {
  const sanitized = redactSecrets(result);
  const text = JSON.stringify(sanitized);
  if (Buffer.byteLength(text) <= limit) return sanitized;
  const id = randomUUID();
  await mkdir(root, { recursive: true });
  await writeFile(join(root, `${id}.json`), text, { flag: "wx", mode: 0o600 });
  return {
    ok: true,
    stored: true,
    id,
    ...(sanitized.completeness ? { completeness: sanitized.completeness } : {}),
    next_actions: [
      { kind: "read_chunk", argv: ["read-chunk", "--id", id, "--offset", "0"] },
    ],
  };
}
export async function readChunk(root, id, offset) {
  if (
    !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(
      id ?? ""
    )
  )
    throw new Error("Invalid result ID");
  if (
    !/^(0|[1-9][0-9]*)$/.test(offset ?? "") ||
    !Number.isSafeInteger(Number(offset))
  )
    throw new Error("Invalid offset");
  const bytes = await readFile(join(root, `${id}.json`));
  const start = Number(offset);
  if (
    start > bytes.length ||
    (start < bytes.length && (bytes[start] & 0xc0) === 0x80)
  )
    throw new Error("Invalid UTF-8 offset");
  let end = Math.min(start + limit, bytes.length);
  while (end < bytes.length && (bytes[end] & 0xc0) === 0x80) end--;
  const next = end < bytes.length ? end : null;
  return {
    ok: true,
    id,
    offset: start,
    text: bytes.subarray(start, end).toString("utf8"),
    next_offset: next,
    next_actions:
      next === null
        ? []
        : [
            {
              kind: "read_chunk",
              argv: ["read-chunk", "--id", id, "--offset", String(next)],
            },
          ],
  };
}
