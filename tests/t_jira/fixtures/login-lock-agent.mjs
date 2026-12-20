// Cross-process fixture for the single interactive login prompt guarantee.
// One process holds the managed login lock; a competing process must receive
// JIRA_AUTH_BUSY and classify as AUTH_BUSY without producing another prompt.
import { appendFileSync } from "node:fs";
import { createLoginGuard } from "../../../scripts/t-jira-auth-otp.mjs";
import { classifyLocalAuthError } from "../../../scripts/t-jira-auth-local.mjs";

let started = false;
process.once("message", async (options) => {
  if (started) return;
  started = true;
  const { lockPath, promptFile, role, hold } = options;
  const guard = createLoginGuard(lockPath, null);
  try {
    await guard.exclusive(async () => {
      appendFileSync(promptFile, `${role}\n`, "utf8");
      if (hold) {
        const released = new Promise((resolve) => {
          process.once("message", (message) => {
            if (message?.type === "release") resolve();
          });
        });
        process.send({ type: "prompt", role });
        await released;
      } else {
        process.send({ type: "prompt", role });
      }
      process.send({ type: "done", role }, () => process.exit(0));
    });
  } catch (error) {
    process.send(
      {
        type: "error",
        role,
        code: error?.code ?? null,
        state: classifyLocalAuthError(error),
      },
      () => process.exit(1)
    );
  }
});
process.once("disconnect", () => process.exit(1));
