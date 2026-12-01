import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { spawnSync } from "node:child_process";

const selector = resolve("scripts/dell_env/worktree-cli.mjs");
test("selects each worktree package and fails when absent", () => {
  const root = mkdtempSync(join(tmpdir(), "selector-"));
  try {
    for (const [worktree, marker] of [
      ["one", "first"],
      ["two", "second"],
    ]) {
      const pkg = join(root, worktree, "node_modules", "@playwright", "test");
      mkdirSync(pkg, { recursive: true });
      writeFileSync(
        join(pkg, "package.json"),
        JSON.stringify({ bin: { playwright: "cli.cjs" } })
      );
      writeFileSync(
        join(pkg, "cli.cjs"),
        `console.log(${JSON.stringify(marker)})`
      );
      const run = spawnSync(process.execPath, [selector, "playwright"], {
        cwd: join(root, worktree),
        encoding: "utf8",
      });
      assert.equal(run.status, 0);
      assert.equal(run.stdout.trim(), marker);
    }
    const absent = spawnSync(process.execPath, [selector, "prettier"], {
      cwd: root,
      encoding: "utf8",
    });
    assert.equal(absent.status, 1);
    assert.match(absent.stderr, /local CLI unavailable/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
