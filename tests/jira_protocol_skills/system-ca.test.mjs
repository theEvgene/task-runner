import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const root = new URL("../../", import.meta.url);
const doc = (name) => new URL(`docs/${name}`, root);
const script = (name) => new URL(`scripts/${name}`, root);

const FORBIDDEN = [
  "NODE_TLS_REJECT_UNAUTHORIZED=0",
  "$env:NODE_TLS_REJECT_UNAUTHORIZED",
  "rejectUnauthorized:false",
  "rejectUnauthorized: false",
  "rejectUnauthorized=false",
  "strictSSL=false",
  "strictSSL: false",
  "--insecure",
  "NODE_NO_WARNINGS",
];

test("t-jira and protocol docs keep system CA without disabling TLS verification", async () => {
  for (const name of ["t-jira.md", "jira-protocol.md"]) {
    const text = await readFile(doc(name), "utf8");
    assert.match(
      text,
      /NODE_USE_SYSTEM_CA=1/,
      `${name} must name NODE_USE_SYSTEM_CA=1`
    );
    assert.match(
      text,
      /TLS verification stays enabled/,
      `${name} must keep TLS verification`
    );
    for (const pattern of FORBIDDEN) {
      assert.doesNotMatch(
        text,
        new RegExp(pattern.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")),
        `${name} must not contain ${pattern}`
      );
    }
  }
});

test("skills and runtime add no TLS bypass or error-handling shim", async () => {
  const targets = [
    new URL("skills/t-jira/SKILL.md", root),
    new URL("skills/t-jira/scripts/resolve.ps1", root),
    doc("t-jira.md"),
    doc("jira-agent-skills.md"),
    doc("jira-protocol.md"),
    doc("jira-protocol-subtasks.md"),
    doc("jira-protocol-read-fields.md"),
    script("t-jira.mjs"),
    script("t-jira-session.mjs"),
    script("t-jira-store.mjs"),
    script("t-jira-chunks.mjs"),
    script("t-jira-eval.mjs"),
    script("jira_protocol/protocol.mjs"),
    script("jira_protocol/operations.mjs"),
    script("jira_protocol/operations-shared.mjs"),
    script("jira_protocol/operations-transition.mjs"),
    script("jira_protocol/operations-assign.mjs"),
    script("jira_protocol/operations-epic.mjs"),
    script("jira_protocol/operations-subtask.mjs"),
    script("jira_protocol/operations-flag.mjs"),
    script("jira_protocol/operations-comment.mjs"),
    script("jira_protocol/ordered-route.mjs"),
    script("jira_protocol/search.mjs"),
    script("jira_protocol/spirit-read.mjs"),
    script("jira_protocol/extract.mjs"),
    script("jira_protocol/html-form.mjs"),
  ];
  for (const target of targets) {
    const text = await readFile(target, "utf8");
    for (const pattern of FORBIDDEN)
      assert.doesNotMatch(
        text,
        new RegExp(pattern.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")),
        `${target} must not contain ${pattern}`
      );
  }
});
