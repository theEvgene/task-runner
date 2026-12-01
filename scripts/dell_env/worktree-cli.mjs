// Select the requested CLI only from this worktree's installed dependency tree.
import { readFileSync, realpathSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { spawnSync } from "node:child_process";

const [tool, ...args] = process.argv.slice(2);
const packages = { prettier: "prettier", playwright: "@playwright/test" };
try {
  if (!packages[tool]) throw new Error("choose prettier or playwright");
  const root = realpathSync(process.cwd());
  const metadata = resolve(
    root,
    "node_modules",
    packages[tool],
    "package.json"
  );
  const pkg = JSON.parse(readFileSync(metadata, "utf8"));
  const entry = typeof pkg.bin === "string" ? pkg.bin : pkg.bin?.[tool];
  if (!entry) throw new Error("package has no requested CLI");
  const result = spawnSync(
    process.execPath,
    [resolve(dirname(metadata), entry), ...args],
    { stdio: "inherit" }
  );
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
} catch (error) {
  process.stderr.write(`local CLI unavailable: ${error.message}\n`);
  process.exitCode = 1;
}
