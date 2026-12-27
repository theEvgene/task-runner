import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { saveLargeResult, readChunk } from "../../scripts/t-jira-chunks.mjs";

test("reconstructs oversized UTF-8 results across bounded chunks", async () => {
  const root = await mkdtemp(join(tmpdir(), "jira-chunks-"));
  try {
    const value = {
      text: "я😀".repeat(10000),
      completeness: { comprehensive: false, gaps: [7] },
    };
    const saved = await saveLargeResult(root, {
      ...value,
      atlToken: "fixture-secret",
    });
    assert.deepEqual(saved.completeness, value.completeness);
    let offset = 0,
      text = "";
    do {
      const chunk = await readChunk(root, saved.id, String(offset));
      assert.ok(Buffer.byteLength(chunk.text) <= 16000);
      text += chunk.text;
      offset = chunk.next_offset;
    } while (offset !== null);
    assert.deepEqual(JSON.parse(text), { ...value, atlToken: "[REDACTED]" });
    await assert.rejects(readChunk(root, "../bad", "0"));
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("reads only a page and lookahead through short positional reads", async (t) => {
  const { default: fs } = await import("node:fs/promises");
  const { syncBuiltinESMExports } = await import("node:module");
  const id = "12345678-1234-4234-8234-123456789abc";
  const data = Buffer.from("abc" + "x".repeat(15999) + "😀" + "y".repeat(20000));
  let position = 3;
  let closed = 0;
  const file = {
    stat: async () => ({ size: data.length }),
    async read(buffer, offset, length, start) {
      assert.equal(start, position);
      assert.ok(start + length <= 16004);
      const bytesRead = data.copy(buffer, offset, start, start + Math.min(length, 4096));
      position += bytesRead;
      return { bytesRead };
    },
    async close() {
      closed++;
    },
  };
  const mock = t.mock.method(fs, "open", async () => file);
  syncBuiltinESMExports();
  t.after(() => {
    mock.mock.restore();
    syncBuiltinESMExports();
  });
  const page = await readChunk(".", id, "3");
  assert.equal(position, 16004);
  assert.equal(page.next_offset, 16002);
  assert.equal(page.text, "x".repeat(15999));
  assert.equal(closed, 1);
  file.read = async () => ({ bytesRead: 0 });
  await assert.rejects(readChunk(".", id, "0"), /Unexpected EOF/);
  assert.equal(closed, 2);
  file.stat = async () => {
    throw new Error("stat failed");
  };
  await assert.rejects(readChunk(".", id, "0"), /stat failed/);
  assert.equal(closed, 3);
});

test("validates offsets and preserves the empty EOF envelope", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "jira-chunks-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const { id } = await saveLargeResult(root, "😀".repeat(4000));
  for (const offset of ["-1", "01", "1.5", "9007199254740992"])
    await assert.rejects(readChunk(root, id, offset), /Invalid offset/);
  for (const offset of ["2", "3", "4", "16003"])
    await assert.rejects(readChunk(root, id, offset), /Invalid UTF-8 offset/);
  assert.deepEqual(await readChunk(root, id, "16002"), {
    ok: true,
    id,
    offset: 16002,
    text: "",
    next_offset: null,
    next_actions: [],
  });
});
