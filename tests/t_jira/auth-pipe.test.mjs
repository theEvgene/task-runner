import test from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  scopedCheck,
  withNativeOperation,
  withNativeChecks,
} from "../../scripts/t-jira-auth-pipe.mjs";
import {
  assertOwnerOnly,
  resolveSessionStore,
} from "../../scripts/t-jira-auth-storage.mjs";

test("one helper per synchronous scope, including exceptional exit", () => {
  const args = [
    "-e",
    `
    const id = require("node:crypto").randomUUID();
    require("node:readline").createInterface({ input: process.stdin })
      .on("line", line => console.log(id + line + "|ok"));
  `,
  ];
  const check = (line) =>
    scopedCheck(process.execPath, args, line, process.env);
  let id;
  assert.throws(
    () =>
      withNativeChecks(() => {
        id = check("a").stdout.slice(0, -1);
        assert.equal(check("b").stdout, id + "b");
        throw new Error("end scope");
      }),
    /end scope/
  );
  assert.equal(check("c"), undefined);
  const next = withNativeChecks(() => check("d"));
  assert.equal(next.status, 0);
  assert.notEqual(next.stdout, id + "d");
});

test(
  "reused PowerShell rejects a replacement with inherited ACLs",
  {
    skip: process.platform !== "win32",
  },
  () => {
    const root = mkdtempSync(join(tmpdir(), "jira-check-"));
    const path = join(root, "store");
    try {
      withNativeChecks(() => {
        resolveSessionStore(path);
        assertOwnerOnly(path);
        rmdirSync(path);
        mkdirSync(path);
        assert.throws(() => assertOwnerOnly(path), {
          code: "JIRA_AUTH_CONFIG",
        });
      });
    } finally {
      rmdirSync(path);
      rmdirSync(root);
    }
  }
);
import { spawn } from "node:child_process";
import { nativeCheck } from "../../scripts/t-jira-auth-storage.mjs";

test(
  "worker proof checks the marker again on the same pipe",
  {
    skip: process.platform !== "win32",
  },
  async () => {
    const child = spawn(
      process.execPath,
      ["-e", "setInterval(()=>{},1000)", "fixture-worker.py"],
      {
        windowsHide: true,
      }
    );
    const closed = new Promise((resolve) => child.once("close", resolve));
    try {
      withNativeChecks(() => {
        const prove = (worker) =>
          nativeCheck(
            {
              action: "worker",
              pid: child.pid,
              privatePaths: [],
              worker,
            },
            true
          );
        assert.match(prove("fixture-worker.py"), /^\d{10,20}$/);
        assert.throws(() => prove("different-worker.py"), {
          code: "JIRA_AUTH_LOCAL_UNAVAILABLE",
        });
      });
    } finally {
      child.kill();
      await closed;
    }
  }
);

test("overlapping operations isolate helpers and close on rejection", async () => {
  const args = [
    "-e",
    'require("node:readline").createInterface({input:process.stdin}).on("line", line => console.log(process.pid + line + "|ok"))',
  ];
  const check = () => scopedCheck(process.execPath, args, "", process.env);
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  let late;
  const run = () => withNativeOperation(async () => {
    const id = withNativeChecks(check).stdout;
    await Promise.resolve();
    assert.equal(withNativeChecks(check).stdout, id);
    late = gate.then(check);
    return id;
  });
  const [a, b] = await Promise.all([run(), run()]);
  assert.notEqual(a, b);
  await assert.rejects(withNativeOperation(async () => {
    check();
    late = gate.then(check);
    throw new Error("failed read");
  }), /failed read/);
  release();
  assert.equal(await late, undefined);
});

test("three fresh PowerShell checks use one process per operation", {
  skip: process.platform !== "win32",
}, async (t) => {
  const args = [
    "-NoProfile", "-NonInteractive", "-Command",
    'while ($null -ne ($line = [Console]::ReadLine())) { [Console]::WriteLine("$PID/$line|ok") }',
  ];
  async function phases() {
    const ids = new Set();
    for (const phase of ["manager", "options", "pre-fetch"]) {
      await Promise.resolve();
      const result = withNativeChecks(() =>
        scopedCheck("powershell.exe", args, phase, process.env)
      );
      assert.equal(result.status, 0);
      const [pid, echoed] = result.stdout.split("/");
      assert.equal(echoed, phase);
      ids.add(pid);
    }
    return ids.size;
  }
  for (const expected of [3, 1]) {
    const start = performance.now();
    const count = await (expected === 3 ? phases() : withNativeOperation(phases));
    t.diagnostic(`${count} launches in ${Math.round(performance.now() - start)} ms`);
    assert.equal(count, expected);
  }
});
