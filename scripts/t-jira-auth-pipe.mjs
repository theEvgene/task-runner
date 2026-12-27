import { AsyncLocalStorage } from "node:async_hooks";
import { Worker, parentPort, workerData } from "node:worker_threads";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";

// The vault API is synchronous. Only the I/O thread waits on PowerShell pipes.
// One outstanding line per check, with no request data on the command line.
function serve({ exe, args }) {
  const child = spawn(exe, args, {
    windowsHide: true,
    stdio: ["pipe", "pipe", "ignore"],
  });
  let pending;
  function reply(status, line = "") {
    if (!pending) return;
    const header = new Int32Array(pending, 0, 2);
    const bytes = Buffer.from(line);
    if (bytes.length > pending.byteLength - 8) status = -1;
    else bytes.copy(Buffer.from(pending, 8));
    header[1] = bytes.length;
    Atomics.store(header, 0, status);
    Atomics.notify(header, 0);
    pending = undefined;
  }
  function stop(status) {
    reply(status === 2 ? 2 : -1);
    child.kill();
    parentPort.close();
  }
  child.on("error", () => stop());
  child.stdin.on("error", () => stop());
  child.on("close", stop);
  createInterface({ input: child.stdout }).on("line", (line) => {
    if (!pending || !line.endsWith("|ok")) return stop();
    reply(1, line.slice(0, -3));
  });
  parentPort.on("message", (message) => {
    if (!message) return stop();
    pending = message.buffer;
    child.stdin.write(message.input + "\n");
  });
}
if (workerData?.jiraNativePipe === true) serve(workerData);

const scopes = new AsyncLocalStorage();

function close(scope) {
  scope.closed = true;
  scope.worker?.postMessage(null);
  scope.worker = undefined;
}

// Each operation owns its pipe. Detached callbacks cannot reopen a closed pipe.
export async function withNativeOperation(fn) {
  const scope = {};
  try {
    return await scopes.run(scope, fn);
  } finally {
    close(scope);
  }
}

export function withNativeChecks(fn) {
  const current = scopes.getStore();
  if (current && !current.closed) return fn();
  const scope = {};
  try {
    return scopes.run(scope, fn);
  } finally {
    close(scope);
  }
}

export function scopedCheck(exe, args, input, env) {
  const scope = scopes.getStore();
  if (!scope || scope.closed) return;
  if (!scope.worker) {
    scope.worker = new Worker(new URL(import.meta.url), {
      workerData: { jiraNativePipe: true, exe, args },
      env,
      execArgv: [],
    });
    scope.worker.on("error", () => {}); // Missing reply fails closed below.
  }
  const buffer = new SharedArrayBuffer(65536 + 8);
  const header = new Int32Array(buffer, 0, 2);
  scope.worker.postMessage({ input, buffer });
  const timedOut = Atomics.wait(header, 0, 0, 15000) === "timed-out";
  if (timedOut || header[0] !== 1) {
    scope.worker.postMessage(null);
    scope.worker = undefined;
    return { status: timedOut ? -1 : header[0] };
  }
  return { status: 0, stdout: Buffer.from(buffer, 8, header[1]).toString() };
}
