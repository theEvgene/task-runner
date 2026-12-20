// Local auth path and runtime guards shared by local entrypoints.
import { readFileSync, realpathSync, statSync } from "node:fs";
import { isAbsolute, relative, sep } from "node:path";
import { helperEnv } from "./t-jira-auth-broker.mjs";
import { ManagedAuthError } from "./t-jira-auth-core.mjs";

export const fail = (code, message) => {
  throw new ManagedAuthError(code, message);
};
// A process that inherited diagnostic TLS key logging (NODE_OPTIONS=
// --tls-keylog=..., SSLKEYLOGFILE=..., --inspect, --require, a legacy token
// variable) must never hold PSK key material, so the broker refuses to start.
export function hasBlockedRuntime(
  env = process.env,
  execArgv = process.execArgv
) {
  return (
    execArgv.length > 0 ||
    Object.keys(helperEnv(env)).length !== Object.keys(env).length
  );
}
export const configFail = () =>
  fail(
    "JIRA_AUTH_CONFIG",
    "Configure the approved local Lenovo authentication profile"
  );
export const inside = (root, path) => {
  const r = relative(root, path);
  return (
    r === "" || (!isAbsolute(r) && r !== ".." && !r.startsWith(".." + sep))
  );
};
export const localPath = (value) => {
  if (typeof value !== "string" || !/^[A-Za-z]:[\\/]/.test(value)) configFail();
  const real = realpathSync(value);
  if (!/^[A-Za-z]:[\\/]/.test(real)) configFail();
  return real;
};
export function bounded(path, limit) {
  const stat = statSync(path);
  if (!stat.isFile() || stat.size > limit) configFail();
  const bytes = readFileSync(path);
  if (bytes.length > limit) configFail();
  return bytes;
}
