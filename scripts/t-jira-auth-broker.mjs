// Volatile session broker: standard TLS-PSK, local loopback only, no session files.
import tls from "node:tls";
import { constants } from "node:crypto";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { writeSync } from "node:fs";
import {
  ManagedAuthError,
  MAX_SESSION_MS,
  sessionValues,
} from "./t-jira-auth-core.mjs";

const ID = "task-runner-jira-auth/1";
const CIPHER = "PSK-AES256-GCM-SHA384";
const LIMIT = 128 * 1024;
const TIMEOUT = 30000;
// Shared machine-readable vocabulary for local session readiness. Every value
// is fixed; no path, credential or server text is ever part of a state.
export const AUTH_STATES = Object.freeze([
  "READY",
  "NETWORK_UNAVAILABLE",
  "BROKER_NOT_RUNNING",
  "WORKER_EPOCH_CHANGED",
  "AUTH_EXPIRED",
  "AUTH_BUSY",
  "AUTH_INTERACTION_REQUIRED",
]);
export const validAuthState = (value) =>
  typeof value === "string" && AUTH_STATES.includes(value);
const TLS = {
  minVersion: "TLSv1.2",
  maxVersion: "TLSv1.2",
  ciphers: CIPHER,
  secureOptions: constants.SSL_OP_NO_TICKET,
};
const unavailable = () =>
  new ManagedAuthError(
    "JIRA_AUTH_LOCAL_UNAVAILABLE",
    "Local memory broker unavailable"
  );
const missing = (state) => {
  const error = new ManagedAuthError();
  if (validAuthState(state)) error.state = state;
  return error;
};
const validKey = (key) => Buffer.isBuffer(key) && key.length === 32;
const validPort = (port) => Number.isInteger(port) && port > 0 && port <= 65535;
const validCipher = (socket) =>
  socket.getCipher()?.name === CIPHER && socket.getProtocol() === "TLSv1.2";
export function helperEnv(env = process.env) {
  const blocked =
    /^(NODE_OPTIONS|NODE_DEBUG|NODE_DEBUG_NATIVE|SSLKEYLOGFILE|NODE_TLS_REJECT_UNAUTHORIZED|JIRA_SESSION_COOKIE|JIRA_ATL_TOKEN|T_JIRA_LEGACY_SESSION_COOKIE|T_JIRA_LEGACY_ATL_TOKEN|JIRA_TOKEN)$/i;
  return Object.fromEntries(
    Object.entries(env).filter(([key]) => !blocked.test(key))
  );
}
function validRecord(value, binding, epoch, now) {
  if (
    !value ||
    typeof value.id !== "string" ||
    value.binding !== binding ||
    value.epoch !== epoch ||
    !Number.isSafeInteger(value.expiresAt) ||
    value.expiresAt <= now ||
    value.expiresAt > now + MAX_SESSION_MS
  )
    return false;
  try {
    sessionValues(value);
    return true;
  } catch {
    return false;
  }
}
function encode(value) {
  const text = JSON.stringify(value) + "\n";
  if (Buffer.byteLength(text) > LIMIT) throw unavailable();
  return text;
}
function receive(socket, onValue, onError) {
  let bytes = Buffer.alloc(0),
    done = false;
  socket.setTimeout(TIMEOUT, () => socket.destroy());
  socket.on("error", () => {
    if (!done) {
      done = true;
      onError();
    }
  });
  socket.on("end", () => {
    if (!done) {
      done = true;
      onError();
    }
  });
  socket.on("close", () => {
    if (!done) {
      done = true;
      onError();
    }
  });
  socket.on("data", (chunk) => {
    if (done) return;
    if (bytes.length + chunk.length > LIMIT) {
      done = true;
      socket.destroy();
      onError();
      return;
    }
    bytes = Buffer.concat([bytes, chunk]);
    const line = bytes.indexOf(10);
    if (line < 0) return;
    done = true;
    try {
      if (line !== bytes.length - 1) throw unavailable();
      onValue(JSON.parse(bytes.subarray(0, line).toString("utf8")));
    } catch {
      socket.destroy();
      onError();
    }
  });
}
// Caller starts this only after a same-transport account verification.
// standby keeps the empty broker alive for one worker epoch: sessions can be
// replaced, cleared and renewed without forking a child under Job Object limits.
export async function startBroker({
  key,
  port,
  record = null,
  standby = false,
  binding,
  epoch,
  now = Date.now,
  heartbeatMs = 10000,
}) {
  if (
    !validKey(key) ||
    !(port === 0 || validPort(port)) ||
    (standby && (typeof binding !== "string" || binding.length === 0))
  )
    throw unavailable();
  let expected;
  try {
    expected = epoch();
  } catch {
    throw unavailable();
  }
  if (typeof expected !== "string" || expected.length === 0)
    throw unavailable();
  if (standby) {
    if (record !== null && !validRecord(record, binding, expected, now()))
      throw unavailable();
  } else if (!validRecord(record, binding, expected, now()))
    throw unavailable();
  let saved = record,
    timer;
  const sockets = new Set();
  function stop(except) {
    saved = null;
    clearInterval(timer);
    if (server.listening) server.close();
    for (const socket of sockets) if (socket !== except) socket.destroy();
  }
  function epochAlive() {
    try {
      return epoch() === expected;
    } catch {
      return false;
    }
  }
  function sessionLive() {
    return saved !== null && validRecord(saved, binding, expected, now());
  }
  function live() {
    if (standby) return epochAlive() && sessionLive();
    return (
      epochAlive() &&
      saved !== null &&
      validRecord(saved, binding, expected, now())
    );
  }
  // Read-only diagnosis. It never replaces, clears or closes the broker; the
  // caller can distinguish readiness states without mutating session state.
  function diagnoseReply() {
    let current;
    try {
      current = epoch();
    } catch {
      current = null;
    }
    if (typeof current !== "string" || current !== expected)
      return {
        ok: true,
        state: "WORKER_EPOCH_CHANGED",
        standby,
        authenticated: false,
      };
    if (saved === null)
      return {
        ok: true,
        state: "AUTH_INTERACTION_REQUIRED",
        standby,
        authenticated: false,
      };
    if (saved.binding !== binding)
      return {
        ok: true,
        state: "AUTH_INTERACTION_REQUIRED",
        standby,
        authenticated: false,
      };
    if (saved.epoch !== expected)
      return {
        ok: true,
        state: "WORKER_EPOCH_CHANGED",
        standby,
        authenticated: false,
      };
    if (!Number.isSafeInteger(saved.expiresAt) || saved.expiresAt <= now())
      return {
        ok: true,
        state: "AUTH_EXPIRED",
        standby,
        authenticated: false,
      };
    if (!validRecord(saved, binding, expected, now()))
      return {
        ok: true,
        state: "AUTH_INTERACTION_REQUIRED",
        standby,
        authenticated: false,
      };
    return { ok: true, state: "READY", standby, authenticated: true };
  }
  function standbyReply(request) {
    let reply = { ok: false, code: "JIRA_AUTH_LOCAL_UNAVAILABLE" },
      close = false;
    if (!epochAlive())
      return { reply: { ok: false, code: "JIRA_AUTH_REQUIRED" }, close: true };
    if (request?.action === "ping")
      reply = { ok: true, standby: true, authenticated: sessionLive() };
    else if (request?.action === "load") {
      if (sessionLive()) reply = { ok: true, record: saved };
      else {
        saved = null;
        reply = { ok: false, code: "JIRA_AUTH_REQUIRED" };
      }
    } else if (request?.action === "replace") {
      if (validRecord(request.record, binding, expected, now())) {
        saved = request.record;
        reply = { ok: true };
      }
    } else if (request?.action === "clear") {
      saved = null;
      reply = { ok: true };
    } else if (
      request?.action === "invalidate" &&
      typeof request.id === "string"
    ) {
      if (saved?.id === request.id) saved = null;
      reply = { ok: true };
    }
    return { reply, close };
  }
  const server = tls.createServer(
    {
      ...TLS,
      handshakeTimeout: TIMEOUT,
      pskCallback: (_socket, identity) => (identity === ID ? key : null),
    },
    (socket) => {
      if (socket.remoteAddress !== "127.0.0.1" || !validCipher(socket)) {
        socket.destroy();
        return;
      }
      sockets.add(socket);
      socket.once("close", () => sockets.delete(socket));
      socket.disableRenegotiation();
      receive(
        socket,
        (request) => {
          let reply = { ok: false, code: "JIRA_AUTH_LOCAL_UNAVAILABLE" },
            close = false;
          if (request?.action === "diagnose") reply = diagnoseReply();
          else if (standby) ({ reply, close } = standbyReply(request));
          else if (!live()) {
            reply = { ok: false, code: "JIRA_AUTH_REQUIRED" };
            close = true;
          } else if (request?.action === "load")
            reply = { ok: true, record: saved };
          else if (
            request?.action === "replace" &&
            validRecord(request.record, binding, saved.epoch, now())
          ) {
            saved = request.record;
            reply = { ok: true };
          } else if (request?.action === "clear") {
            reply = { ok: true };
            close = true;
          } else if (
            request?.action === "invalidate" &&
            typeof request.id === "string"
          ) {
            reply = { ok: true };
            close = saved.id === request.id;
          }
          if (close) stop(socket);
          socket.end(encode(reply));
        },
        () => socket.destroy()
      );
    }
  );
  server.maxConnections = 8;
  server.on("tlsClientError", () => {});
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen({ host: "127.0.0.1", port, exclusive: true }, resolve);
  }).catch(() => {
    throw unavailable();
  });
  server.on("error", () => stop());
  server.once("close", () => {
    saved = null;
    clearInterval(timer);
  });
  timer = setInterval(() => {
    if (standby) {
      if (!epochAlive()) stop();
      else if (saved !== null && !sessionLive()) saved = null;
    } else if (!live()) stop();
  }, heartbeatMs);
  timer.unref();
  return { port: server.address().port, close: () => stop(), server };
}
export function brokerCall({ key, port, request }) {
  if (!validKey(key) || !validPort(port)) return Promise.reject(unavailable());
  return new Promise((resolve, reject) => {
    let connected = false,
      done = false;
    const finish = (error, value) => {
      if (done) return;
      done = true;
      socket.destroy();
      if (error) reject(error);
      else resolve(value);
    };
    // PSK-only suite has no server certificate/hostname. TLS authenticates
    // possession of the shared key; no certificate-based suites are enabled.
    const socket = tls.connect(
      {
        ...TLS,
        host: "127.0.0.1",
        port,
        pskCallback: () => ({ identity: ID, psk: key }),
        rejectUnauthorized: true,
        checkServerIdentity: (_host, cert) =>
          Object.keys(cert).length === 0 ? undefined : unavailable(),
      },
      () => {
        if (!socket.authorized || !validCipher(socket)) {
          finish(unavailable());
          return;
        }
        connected = true;
        socket.disableRenegotiation();
        receive(
          socket,
          (value) => finish(null, value),
          () => finish(unavailable())
        );
        try {
          socket.write(encode(request));
        } catch {
          finish(unavailable());
        }
      }
    );
    socket.setTimeout(TIMEOUT, () => finish(unavailable()));
    socket.once("error", (error) =>
      finish(
        !connected && error.code === "ECONNREFUSED"
          ? missing("BROKER_NOT_RUNNING")
          : unavailable()
      )
    );
    socket.once("close", () => finish(unavailable()));
  });
}
// The existing CLI transport factory is synchronous. Keep that contract; the
// helper is a bounded local subprocess with captured pipes, never CLI output.
export function callSync(key, port, request) {
  const result = spawnSync(
    process.execPath,
    [fileURLToPath(import.meta.url), "--local-client"],
    {
      input: encode({ key: key.toString("base64"), port, request }),
      encoding: "utf8",
      env: helperEnv(),
      timeout: TIMEOUT + 5000,
      maxBuffer: LIMIT,
      windowsHide: true,
      stdio: ["pipe", "ignore", "ignore", "pipe"],
    }
  );
  if (result.status !== 0 || result.error) throw unavailable();
  let reply;
  try {
    reply = JSON.parse(result.output[3]);
  } catch {
    throw unavailable();
  }
  if (reply?.ok === true) return reply;
  if (reply?.code === "JIRA_AUTH_REQUIRED")
    throw missing(validAuthState(reply.state) ? reply.state : undefined);
  throw unavailable();
}
if (
  process.argv[2] === "--local-client" &&
  process.argv[1] &&
  fileURLToPath(import.meta.url) === process.argv[1]
) {
  try {
    let raw = "";
    for await (const chunk of process.stdin) {
      raw += chunk;
      if (Buffer.byteLength(raw) > LIMIT) throw unavailable();
    }
    const { key, port, request } = JSON.parse(raw);
    const reply = await brokerCall({
      key: Buffer.from(key, "base64"),
      port,
      request,
    });
    writeSync(3, encode(reply));
  } catch (error) {
    try {
      const failure = {
        ok: false,
        code:
          error instanceof ManagedAuthError
            ? error.code
            : "JIRA_AUTH_LOCAL_UNAVAILABLE",
      };
      if (validAuthState(error?.state)) failure.state = error.state;
      writeSync(3, encode(failure));
    } catch {
      process.exitCode = 1;
    }
  }
}
