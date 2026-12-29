import { spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const mode = process.argv[2];
if (!["--full", "--coverage"].includes(mode) || process.argv.length !== 3)
  throw new Error("Expected --full or --coverage");

const coverage = mode === "--coverage";
const python =
  process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");

function run(command, ...args) {
  const result = spawnSync(command, args, { stdio: "inherit" });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exitCode ||= result.status ?? 1;
}

// unittest descends into packages. Start separate discovery at each unpackaged area.
const roots = ["tests", join("evals", "fleet")];
for (const area of readdirSync("tests", { withFileTypes: true })) {
  const path = join("tests", area.name);
  if (
    area.isDirectory() &&
    !existsSync(join(path, "__init__.py")) &&
    readdirSync(path).some((name) => /^test_.*\.py$/.test(name))
  )
    roots.push(path);
}

const temp = coverage && mkdtempSync(join(tmpdir(), "task-runner-coverage-"));
try {
  if (coverage) process.env.COVERAGE_FILE = join(temp, ".coverage");
  const prefix = coverage ? ["-m", "coverage", "run", "--append"] : [];
  for (const root of roots)
    run(python, ...prefix, "-m", "unittest", "discover", "-s", root);
  if (coverage) run(python, "-m", "coverage", "report");
  run(
    process.execPath,
    "--test",
    ...(coverage ? ["--experimental-test-coverage"] : [])
  );
} finally {
  if (temp) rmSync(temp, { recursive: true, force: true });
}
