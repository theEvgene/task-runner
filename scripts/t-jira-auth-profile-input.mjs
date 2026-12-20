// Profile/enrollment input validation shared by local auth entrypoints.
import { realpathSync } from "node:fs";
import { basename } from "node:path";
import { ManagedAuthError } from "./t-jira-auth-core.mjs";

const configFail = () => {
  throw new ManagedAuthError(
    "JIRA_AUTH_CONFIG",
    "Configure the approved local Lenovo authentication profile"
  );
};
export function decodeEnrollment(bytes) {
  try {
    return new TextDecoder("utf-8", { fatal: true })
      .decode(bytes)
      .replace(/\r?\n$/, "");
  } catch {
    configFail();
  }
}
export function checkProfileInput(path) {
  const check = (name) => {
    const base = basename(name)
      .split(":")[0]
      .replace(/[. ]+$/, "");
    if (
      /^(session\.aesgcm|session\.txt|session-valid-[a-f0-9]{64}|login\.lock|otp-state\.json|legacy-pause\.json)$/i.test(
        base
      ) ||
      /^\.git$/i.test(base)
    )
      configFail();
  };
  for (const part of String(path ?? "").split(/[\\/]/)) {
    if (/^\.git$/i.test(part)) configFail();
  }
  check(path);
  try {
    check(realpathSync.native(path));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
}
