// Select the requested CLI only from this worktree's installed dependency tree.
import { readFileSync, realpathSync, statSync } from "node:fs";
import { dirname, isAbsolute, resolve, relative } from "node:path";
import { createRequire } from "node:module";
import { spawnSync } from "node:child_process";

const packages = { prettier: "prettier", playwright: "@playwright/test" };
function localTool(tool) {
  if (!Object.hasOwn(packages, tool)) throw new Error("choose prettier or playwright");
  const root = realpathSync(process.cwd());
  const metadata = resolve(root, "node_modules", packages[tool], "package.json");
  const pkg = JSON.parse(readFileSync(metadata, "utf8"));
  const entry = typeof pkg.bin === "string" ? pkg.bin : pkg.bin?.[tool];
  if (!entry) throw new Error("package has no requested CLI");
  const cli = realpathSync(resolve(dirname(metadata), entry));
  if (!statSync(cli).isFile()) throw new Error("local CLI is not a file");
  return { metadata, pkg, cli };
}

function atLeast(actual, minimum) {
  const a = actual.split(".").map(Number);
  const b = minimum.split(".").map(Number);
  for (let i = 0; i < 3; i++) {
    if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0);
  }
  return true;
}

async function probePlaywright(browsers) {
  let selected;
  try { selected = localTool("playwright"); }
  catch { return { ok: false, reason: "cli-missing" }; }
  let playwright;
  try {
    const req = createRequire(selected.metadata);
    const pwPath = req.resolve("playwright/package.json");
    const pw = JSON.parse(readFileSync(pwPath, "utf8"));
    const core = JSON.parse(readFileSync(createRequire(pwPath).resolve("playwright-core/package.json"), "utf8"));
    if (typeof selected.pkg.version !== "string" || selected.pkg.version !== pw.version || pw.version !== core.version) {
      return { ok: false, reason: "version-mismatch" };
    }
    for (const pkg of [selected.pkg, pw, core]) {
      const engine = pkg.engines?.node;
      if (engine !== undefined) {
        const minimum = /^>=\s*(\d+(?:\.\d+){0,2})$/.exec(engine);
        if (!minimum || !atLeast(process.versions.node, minimum[1])) {
          return { ok: false, reason: "node-version-unsupported" };
        }
      }
    }
    playwright = req("playwright");
  } catch { return { ok: false, reason: "dependency-unavailable" }; }
  const cache = process.env.PLAYWRIGHT_BROWSERS_PATH;
  if (!cache || !isAbsolute(cache) || !statSync(cache, { throwIfNoEntry: false })?.isDirectory()) {
    return { ok: false, reason: "browser-cache-unavailable" };
  }
  for (const name of browsers) {
    if (!["chromium", "firefox", "webkit"].includes(name)) return { ok: false, reason: "browser-invalid" };
    const browserType = playwright[name];
    try {
      // A real headless launch also checks the Chromium headless-shell build.
      // No config, test, install command or browser download is invoked here.
      const location = relative(realpathSync(cache), browserType.executablePath());
      if (isAbsolute(location) || location === ".." || /^\.\.[\\/]/.test(location)) {
        return { ok: false, reason: "browser-outside-cache", browser: name };
      }
      const browser = await browserType.launch({ headless: true, timeout: 10000 });
      await browser.close();
    } catch { return { ok: false, reason: "browser-unavailable", browser: name }; }
  }
  return { ok: true, cli: selected.cli, node: process.execPath, version: selected.pkg.version };
}

const [tool, ...args] = process.argv.slice(2);
try {
  if (tool === "probe-playwright") {
    const result = await probePlaywright(args);
    process.stdout.write(JSON.stringify(result) + "\n");
    process.exitCode = result.ok ? 0 : 2;
  } else {
    const selected = localTool(tool);
    const result = spawnSync(process.execPath, [selected.cli, ...args], { stdio: "inherit" });
    if (result.error) throw result.error;
    process.exitCode = result.status ?? 1;
  }
} catch (error) {
  process.stderr.write("local CLI unavailable: " + error.message + "\n");
  process.exitCode = 1;
}
