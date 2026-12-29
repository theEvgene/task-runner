import assert from "node:assert/strict";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { run, setup } from "./fixtures/bridge-route-harness.mjs";

const id = "22222222-2222-4222-8222-222222222222";
const args = ["read-chunk", "--id", id, "--offset", "0"];

test("bridge reads bounded multi-page slices locally and preserves continuation", (t) => {
  const ctx = setup(t, { shared: true });
  const dir = join(ctx.sharedDell, "t-jira-chunks");
  mkdirSync(dir);
  const env = ctx.env([]);
  delete env.T_JIRA_CHUNK_DIR;
  const read = (argv) => run(["--mode", "bridge", ...argv], env);
  const prefix = "x".repeat(47999);
  const path = join(dir, id + ".json");
  writeFileSync(path, prefix + "😀?token=hidden");
  const single = read(args).json;
  assert.equal(single.next_offset, 16000);
  assert.deepEqual(single, read([...args, "--pages", "1"]).json);
  const first = read([...args, "--pages", "3"]).json;
  assert.equal(first.text, prefix);
  assert.equal(first.next_offset, 47999);
  assert.deepEqual(first.next_actions[0].argv, [
    ...args.slice(0, -1), "47999", "--pages", "3",
  ]);
  const last = read(first.next_actions[0].argv).json;
  assert.equal(last.text, "😀?token=[REDACTED]");
  assert.equal(last.next_offset, null);
  assert.deepEqual(last.next_actions, []);
  writeFileSync(path, "\0".repeat(48000));
  const oversized = read([...args, "--pages", "3"]);
  assert.equal(oversized.status, 1);
  assert.ok(Buffer.byteLength(oversized.stdout) < 262144);
  assert.deepEqual(ctx.requests(), []);
});

test("pages is a bounded integer exclusive to read-chunk", (t) => {
  const env = setup(t).env([]);
  for (const n of ["0", "4", "1.5", "03"]) {
    assert.equal(run([...args, "--pages", n], env).status, 2);
  }
  assert.equal(run(["workflows", "--pages", "2"], env).status, 2);
});
