import test from "node:test";
import assert from "node:assert/strict";
import { scopedCheck, withNativeChecks } from "../../scripts/t-jira-auth-pipe.mjs";
import { runRead } from "../../scripts/t-jira-read.mjs";

const args = [
  "-e",
  'require("node:readline").createInterface({input:process.stdin}).on("line", () => console.log(process.pid + "|ok"))',
];
const check = () => scopedCheck(process.execPath, args, "", process.env);
const validated = {
  issueKey: "LEL-1",
  fields: ["summary"],
  assignee: "fixture",
  instance: "jira3",
  project: "LEL",
  terms: ["fixture"],
};

for (const command of ["extract", "siblings", "edit-meta", "search", "read-fields"]) {
  test(command + " keeps the managed helper through dispatch", async () => {
    const env = { T_JIRA_HTTP_AUTH: "managed" };
    // These commands must bypass Spirit executor selection even on conflict.
    if (!["search", "read-fields"].includes(command))
      env.T_JIRA_READ_EXECUTOR = "spirit";
    const ids = [];
    const stop = new Error("offline request");
    const makeTransport = async () => {
      ids.push(withNativeChecks(check).stdout);
      await Promise.resolve();
      ids.push(withNativeChecks(check).stdout);
      return {
        origin: "http://localhost",
        async request() {
          await Promise.resolve();
          ids.push(withNativeChecks(check).stdout);
          throw stop;
        },
      };
    };
    await runRead(command, validated, makeTransport, env).catch((error) => {
      if (error !== stop) throw error;
    });
    assert.match(ids[0], /^\d+$/);
    assert.deepEqual(ids, [ids[0], ids[0], ids[0]]);
    assert.equal(check(), undefined);
  });
}
