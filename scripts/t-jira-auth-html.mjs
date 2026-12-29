import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { delimiter, isAbsolute, join, resolve } from "node:path";
import { existsSync } from "node:fs";
export function parseWikiHtml(id, input, remaining) {
  const python = (process.env.PATH ?? "")
    .split(delimiter)
    .filter(
      (d) =>
        isAbsolute(d) &&
        resolve(d).toLowerCase() !== process.cwd().toLowerCase() &&
        !/WindowsApps/i.test(d)
    )
    .map((d) =>
      join(d, process.platform === "win32" ? "python.exe" : "python3")
    )
    .find((p) => existsSync(p));
  const timeout = Math.min(15000, remaining);
  if (!python || timeout <= 0) throw Error();
  const result = spawnSync(
    python,
    [
      "-I",
      "-B",
      "-S",
      fileURLToPath(new URL("./t-jira-auth-html.py", import.meta.url)),
    ],
    {
      input: id + "\n" + input,
      timeout,
      maxBuffer: 16 * 1024 * 1024,
      env: { SystemRoot: process.env.SystemRoot },
      windowsHide: true,
      stdio: ["pipe", "pipe", "ignore"],
    }
  );
  if (result.status !== 0 || result.error) throw Error();
  const { title, html } = JSON.parse(result.stdout);
  return { title, html };
}
