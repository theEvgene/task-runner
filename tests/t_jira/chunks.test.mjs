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
