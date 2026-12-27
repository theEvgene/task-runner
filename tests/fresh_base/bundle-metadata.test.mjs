import { deepStrictEqual, throws } from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { bundleMetadata } from "../../scripts/fresh_base/lib.mjs";

test("bundle metadata covers empty, full and partial chunks", (t) => {
  const root = mkdtempSync(join(tmpdir(), "fresh-base-hash-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const path = join(root, "base.bundle");
  throws(() => bundleMetadata(path), { code: "ENOENT" });
  for (const bytes of [0, 1024 * 1024, 2 * 1024 * 1024 + 17]) {
    const data = Buffer.alloc(bytes, "abc");
    writeFileSync(path, data);
    deepStrictEqual(bundleMetadata(path), {
      sha256: createHash("sha256").update(data).digest("hex"),
      bytes,
    });
  }
});
