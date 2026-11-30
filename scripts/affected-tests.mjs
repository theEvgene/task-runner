#!/usr/bin/env node
// Thin package.json bridge for scripts/affected_tests.py (discovers Python on Dell/Windows).
import { existsSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const pyScript = join(here, "affected_tests.py");

function resolvePython() {
  if (process.env.PYTHON && existsSync(process.env.PYTHON))
    return [process.env.PYTHON];
  const localAppData = process.env.LOCALAPPDATA;
  if (localAppData) {
    for (const ver of ["Python313", "Python312", "Python311"]) {
      const candidate = join(
        localAppData,
        "Programs",
        "Python",
        ver,
        "python.exe"
      );
      if (existsSync(candidate)) return [candidate];
    }
  }
  for (const bin of ["python3", "python"]) {
    const probe = spawnSync(bin, ["--version"], {
      encoding: "utf8",
      timeout: 3000,
    });
    if (
      probe.status === 0 &&
      /Python 3\./.test((probe.stdout || "") + (probe.stderr || ""))
    ) {
      return [bin];
    }
  }
  const pyLauncher = spawnSync("py", ["-3", "--version"], {
    encoding: "utf8",
    timeout: 3000,
  });
  if (pyLauncher.status === 0) return ["py", "-3"];
  throw new Error(
    "No Python 3 interpreter found for scripts/affected_tests.py"
  );
}

const pyCmd = resolvePython();
const res = spawnSync(
  pyCmd[0],
  [
    ...pyCmd.slice(1),
    pyScript,
    "--node",
    process.execPath,
    ...process.argv.slice(2),
  ],
  { stdio: "inherit", cwd: resolve(here, "..") }
);
process.exit(res.status ?? 1);
