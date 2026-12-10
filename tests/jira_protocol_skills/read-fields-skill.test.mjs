import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const root = new URL("../../", import.meta.url);
const rootPath = fileURLToPath(root);
const launcher = join(rootPath, "scripts", "t-jira.mjs");

test("read-fields contract binds docs, completeness ledger, and t-jira validate", async (t) => {
  const skill = await readFile(new URL("skills/t-jira/SKILL.md", root), "utf8");
  assert.match(skill, /^\uFEFF?---\r?\nname: t-jira\r?\n/);

  const tJiraDoc = await readFile(new URL("docs/t-jira.md", root), "utf8");
  assert.match(tJiraDoc, /validate selected fields before reading/);

  const doc = await readFile(
    new URL("docs/jira-protocol-read-fields.md", root),
    "utf8"
  );
  assert.match(
    doc,
    /read-fields --issue LEL-4122 --fields summary,status,assignee/
  );
  assert.match(doc, /--max-bytes/);
  assert.match(doc, /completeness\.comprehensive/);
  assert.match(doc, /visibilityLimits/);
  assert.match(doc, /field_unobserved_permission_or_configuration/);
  assert.match(doc, /customfield_10641/);
  assert.match(doc, /commentsFetched/);
  assert.match(doc, /parentFetched/);
  assert.match(doc, /HTTP 401\/403 is terminal/);

  const temporary = await mkdtemp(join(tmpdir(), "t-jira-rf-"));
  t.after(() => rm(temporary, { recursive: true, force: true }));
  const env = {
    ...process.env,
    T_JIRA_LOG_FILE: join(temporary, "t-jira.jsonl"),
  };

  const validated = spawnSync(
    process.execPath,
    [
      launcher,
      "validate",
      "--issue",
      "LEL-1234",
      "--fields",
      "summary,status,assignee",
    ],
    { cwd: rootPath, encoding: "utf8", env }
  );
  assert.equal(validated.status, 0, validated.stderr || validated.stdout);
  assert.deepEqual(JSON.parse(validated.stdout), {
    ok: true,
    command: "read-fields",
    issue: "LEL-1234",
    fields: ["summary", "status", "assignee"],
    next_actions: [],
  });
});

test("compact receipt example stays out of t-jira docs and skill", async () => {
  for (const rel of [
    "skills/t-jira/SKILL.md",
    "docs/t-jira.md",
    "docs/jira-protocol-read-fields.md",
  ]) {
    const text = await readFile(new URL(rel, root), "utf8");
    assert.doesNotMatch(text, /JIRA_(?:SESSION_COOKIE|TEST_TOKEN)='[^']{8}/);
  }
});
