import { randomUUID } from "node:crypto";
import { mkdir, open, writeFile } from "node:fs/promises";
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
export async function readChunk(root, id, offset, pages = 1) {
  if (!Number.isInteger(pages) || pages < 1 || pages > 3)
    throw new Error("Invalid page count");
  const capacity = limit * pages;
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
  const start = Number(offset);
  const file = await open(join(root, `${id}.json`), "r");
  let bytes, size;
  try {
    size = (await file.stat()).size;
    if (start > size) throw new Error("Invalid UTF-8 offset");
    // One byte beyond the page identifies a split UTF-8 sequence.
    bytes = Buffer.alloc(Math.min(capacity + 1, size - start));
    let filled = 0;
    while (filled < bytes.length) {
      const { bytesRead } = await file.read(
        bytes,
        filled,
        bytes.length - filled,
        start + filled
      );
      if (!bytesRead) throw new Error("Unexpected EOF reading result");
      filled += bytesRead;
    }
  } finally {
    await file.close();
  }
  if (bytes.length && (bytes[0] & 0xc0) === 0x80)
    throw new Error("Invalid UTF-8 offset");
  let end = Math.min(capacity, bytes.length);
  while (end < bytes.length && (bytes[end] & 0xc0) === 0x80) end--;
  const next = start + end < size ? start + end : null;
  return {
    ok: true,
    id,
    offset: start,
    text: bytes.subarray(0, end).toString("utf8"),
    next_offset: next,
    next_actions:
      next === null
        ? []
        : [
            {
              kind: "read_chunk",
              argv: [
                "read-chunk", "--id", id, "--offset", String(next),
                ...(pages > 1 ? ["--pages", String(pages)] : []),
              ],
            },
          ],
  };
}
