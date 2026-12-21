import { createHash } from "node:crypto";
import { ManagedAuthError } from "../t-jira-auth-core.mjs";
import { recordTimingEvent } from "../t_jira/timings.mjs";

const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
const MAX_REDIRECTS = 5;
export class JiraProtocolError extends Error {
  constructor(message, { status, details, transportError } = {}) {
    super(message);
    this.name = "JiraProtocolError";
    this.status = status;
    this.details = details;
    if (transportError === "timeout" || transportError === "network")
      this.transportError = transportError;
  }
}

function isTimeoutError(error) {
  for (let current = error, depth = 0; current && depth < 5; depth++) {
    if (
      current.name === "TimeoutError" ||
      current.name === "AbortError" ||
      current.code === "ABORT_ERR" ||
      current.code === "ETIMEDOUT" ||
      current.code === "UND_ERR_CONNECT_TIMEOUT" ||
      current.code === "UND_ERR_HEADERS_TIMEOUT" ||
      current.code === "UND_ERR_BODY_TIMEOUT"
    )
      return true;
    current = current.cause;
  }
  return false;
}

export class JiraAmbiguousOutcome extends Error {
  constructor(message, options = {}) {
    super(message, options);
    this.name = "JiraAmbiguousOutcome";
    if (
      typeof options.issueKey === "string" &&
      /^LEL-\d+$/.test(options.issueKey)
    )
      this.issueKey = options.issueKey;
    if (options.verification) this.verification = options.verification;
  }
}

export function canonicalJson(value) {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}

export function confirmationDigest(operation) {
  return createHash("sha256").update(canonicalJson(operation)).digest("hex");
}

const SECRET_KEY =
  /(?:atl_?token|auth[_-]?token|formtoken|authorization|set-?cookie|cookie|session|secret|passwd|password|credential)/i;

function redactTokenInputs(value) {
  return value.replace(/<input\b[^>]*>/gi, (tag) => {
    const identifiesToken =
      /(?:\s)(?:name|id)\s*=\s*(?:"(?:atl_?token|formtoken)"|'(?:atl_?token|formtoken)'|(?:atl_?token|formtoken)(?=\s|\/?\s*>))/i.test(
        tag
      );
    if (!identifiesToken) return tag;
    return tag.replace(
      /(\svalue\s*=\s*)(?:"[^"]*"|'[^']*'|[^\s>]+)/i,
      '$1"[REDACTED]"'
    );
  });
}

export function redactSecrets(value) {
  if (Array.isArray(value)) return value.map(redactSecrets);
  if (value && typeof value === "object")
    return Object.fromEntries(
      Object.entries(value).map(([key, entry]) => [
        key,
        SECRET_KEY.test(key) ? "[REDACTED]" : redactSecrets(entry),
      ])
    );
  if (typeof value !== "string") return value;
  return redactTokenInputs(value).replace(
    /([?&][^?&#=\s"'<>]*(?:token|auth|session|cookie)[^?&#=\s"'<>]*=)[^&#\s"'<>]*/gi,
    "$1[REDACTED]"
  );
}

function responseDetails(payload) {
  if (!payload || typeof payload !== "object") return undefined;
  const errors = payload.errors;
  const messages = payload.errorMessages;
  return {
    ...(errors && typeof errors === "object" ? { errors } : {}),
    ...(Array.isArray(messages) ? { errorMessages: messages } : {}),
  };
}

export class JiraTransport {
  constructor({
    origin = "https://jira3.tcsbank.ru",
    cookie,
    atlToken,
    timeoutMs = 20_000,
    fetchImpl = globalThis.fetch,
    allowTestOrigin = false,
  } = {}) {
    if (!cookie) throw new JiraProtocolError("JIRA_SESSION_COOKIE is required");
    let parsed;
    try {
      parsed = new URL(origin);
    } catch {
      throw new JiraProtocolError("JIRA_BASE_URL must be an absolute URL");
    }
    const productionOrigin = "https://jira3.tcsbank.ru";
    const loopback = new Set(["localhost", "127.0.0.1", "[::1]"]);
    const allowedTestOrigin =
      allowTestOrigin &&
      /^https?:$/.test(parsed.protocol) &&
      loopback.has(parsed.hostname);
    if (parsed.origin !== productionOrigin && !allowedTestOrigin)
      throw new JiraProtocolError(
        "Jira origin must be https://jira3.tcsbank.ru; test mode permits loopback origins only"
      );
    this.origin = parsed.origin;
    this.cookie = cookie;
    this.atlToken = atlToken;
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
  }

  url(path, query = {}) {
    const url = new URL(path, this.origin);
    if (url.origin !== this.origin)
      throw new JiraProtocolError(
        "Jira request URL must stay on the configured origin"
      );
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null)
        url.searchParams.set(key, String(value));
    }
    return url;
  }

  async request(args = {}) {
    const timingStarted = Date.now();
    const timingMethod = String(args.method ?? "GET").toUpperCase();
    const pathDigest = createHash("sha256")
      .update(String(args.path ?? ""))
      .digest("hex")
      .slice(0, 16);
    let timingOutcome = "ok";
    try {
      return await this._requestImpl(args);
    } catch (error) {
      timingOutcome =
        error?.transportError === "timeout" || error?.name === "TimeoutError"
          ? "timeout"
          : "error";
      throw error;
    } finally {
      recordTimingEvent({
        action_type: `jira:http:${timingMethod}${args.mutation ? ":mutate" : ":read"}`,
        stage: "external_request",
        tool: "t-jira",
        host: process.env.T_OPERATION_HOST ?? "lenovo",
        duration_ms: Date.now() - timingStarted,
        outcome: timingOutcome,
        resource_key: `sha:${pathDigest}`,
      });
    }
  }

  async _requestImpl({
    method = "GET",
    path,
    query,
    json,
    form,
    expect = "json",
    mutation = false,
  }) {
    const url = this.url(path, query);
    const headers = {
      accept:
        expect === "json"
          ? "application/json, text/javascript, */*; q=0.01"
          : "text/html, application/json;q=0.9, */*;q=0.8",
      cookie: this.cookie,
      "x-requested-with": "XMLHttpRequest",
      "x-atlassian-greenhopper-gadget": "false",
    };
    let body;
    if (json !== undefined) {
      headers["content-type"] = "application/json";
      body = JSON.stringify(json);
    } else if (form !== undefined) {
      headers["content-type"] =
        "application/x-www-form-urlencoded; charset=UTF-8";
      body = form instanceof URLSearchParams ? form.toString() : String(form);
    }
    let response;
    let requestUrl = url;
    let requestMethod = method;
    let requestBody = body;
    let followedRedirect = false;
    const failTransport = (error) => {
      if (error instanceof ManagedAuthError) {
        this.authRequired = error.code === "JIRA_AUTH_REQUIRED";
        if (!mutation) throw error;
        const uncertain = new JiraAmbiguousOutcome(
          "Jira authorization lost after a write may have started; reconcile the original operation",
          { cause: error }
        );
        uncertain.code = error.code;
        throw uncertain;
      }
      if (error instanceof JiraProtocolError && !mutation) throw error;
      const ErrorType = mutation ? JiraAmbiguousOutcome : JiraProtocolError;
      throw new ErrorType(
        mutation
          ? "transport failed after a Jira write may have started"
          : "Jira request failed before a readable response",
        mutation
          ? { cause: error }
          : {
              cause: error,
              transportError: isTimeoutError(error) ? "timeout" : "network",
            }
      );
    };
    const failProtocol = (message, options) => {
      const error = new JiraProtocolError(message, options);
      if (!mutation) throw error;
      throw new JiraAmbiguousOutcome(
        "transport failed after a Jira write may have started",
        { cause: error }
      );
    };
    for (let redirects = 0; ; redirects += 1) {
      if (requestUrl.origin !== this.origin)
        failProtocol("Jira redirect left the configured origin");
      try {
        response = await this.fetchImpl(requestUrl, {
          method: requestMethod,
          headers,
          body: requestBody,
          redirect: "manual",
          signal: AbortSignal.timeout(this.timeoutMs),
        });
      } catch (error) {
        failTransport(error);
      }
      if (response.url) {
        let responseUrl;
        try {
          responseUrl = new URL(response.url);
        } catch {
          failProtocol("Jira response URL is invalid");
        }
        if (responseUrl.origin !== this.origin)
          failProtocol("Jira response came from another origin");
      }
      if (!REDIRECT_STATUSES.has(response.status)) break;
      const location = response.headers.get("location")?.trim();
      if (!location) failProtocol("Jira redirect location is missing");
      if (redirects >= MAX_REDIRECTS)
        failProtocol("Jira redirect limit exceeded");
      let nextUrl;
      try {
        nextUrl = new URL(location, requestUrl);
      } catch {
        failProtocol("Jira redirect location is invalid");
      }
      if (
        nextUrl.origin !== this.origin ||
        nextUrl.protocol !== requestUrl.protocol
      )
        failProtocol("Jira redirect left the configured origin");
      if (nextUrl.username || nextUrl.password)
        failProtocol("Jira redirect location must not contain credentials");
      if (
        response.status === 303 ||
        ((response.status === 301 || response.status === 302) &&
          requestMethod === "POST")
      ) {
        requestMethod = "GET";
        requestBody = undefined;
      }
      requestUrl = nextUrl;
      followedRedirect = true;
    }

    let text;
    try {
      text = await response.text();
    } catch (error) {
      if (response.status === 401 || response.status === 403) {
        if (mutation && followedRedirect)
          throw new JiraAmbiguousOutcome(
            `Jira returned HTTP ${response.status} after a write may have started`
          );
        throw new JiraProtocolError(`Jira returned HTTP ${response.status}`, {
          status: response.status,
        });
      }
      if (mutation)
        throw new JiraAmbiguousOutcome("Jira response body could not be read", {
          cause: error,
        });
      throw new JiraProtocolError("Jira response body could not be read", {
        transportError: isTimeoutError(error) ? "timeout" : "network",
      });
    }
    let payload;
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch {
        payload = text;
      }
    } else {
      payload = null;
    }

    if (!response.ok) {
      if (mutation && (followedRedirect || response.status >= 500))
        throw new JiraAmbiguousOutcome(
          `Jira returned HTTP ${response.status} after a write may have started`
        );
      throw new JiraProtocolError(`Jira returned HTTP ${response.status}`, {
        status: response.status,
        details: responseDetails(payload),
      });
    }
    if (
      expect === "json" &&
      (payload === null || typeof payload !== "object")
    ) {
      const ErrorType = mutation ? JiraAmbiguousOutcome : JiraProtocolError;
      throw new ErrorType(
        mutation
          ? "Jira returned an unreadable success response after a write may have completed"
          : "Jira returned a non-JSON response"
      );
    }
    return { payload, response };
  }
}
