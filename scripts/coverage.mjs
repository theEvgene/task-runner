import { spawnSync } from "node:child_process";
import { mkdtempSync, readdirSync, rmSync } from "node:fs";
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

// Isolate same-named modules and keep sibling imports available to each area.
const roots = [join("evals", "fleet")];
for (const area of readdirSync("tests", { withFileTypes: true })) {
  const path = join("tests", area.name);
  const isTest = (name) => /^test_.*\.py$/.test(name);
  if (area.isDirectory() ? readdirSync(path).some(isTest) : isTest(area.name))
    roots.push(path);
}

const temp = coverage && mkdtempSync(join(tmpdir(), "task-runner-coverage-"));
try {
  if (coverage) process.env.COVERAGE_FILE = join(temp, ".coverage");
  const prefix = coverage ? ["-m", "coverage", "run", "--append"] : [];
  // Only the explicit area may select tests or change collection mode.
  delete process.env.PYTEST_ADDOPTS;
  for (const root of roots)
    run(python, ...prefix, "-m", "pytest", "-o", "addopts=", root);
  if (coverage) run(python, "-m", "coverage", "report");
  run(
    process.execPath,
    "--test",
    ...(coverage ? ["--experimental-test-coverage"] : [])
  );
} finally {
  if (temp) rmSync(temp, { recursive: true, force: true });
}
