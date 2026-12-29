import test from "node:test";
import assert from "node:assert/strict";
import { readWikiPages, runLogin } from "../../scripts/t-jira-auth-idhub.mjs";
import {
  settings,
  fixture,
  redirect,
  json,
  AUTHORIZE,
  LEGACY_COOKIES,
  JIRA,
  START,
  LANDING,
  CALLBACK,
} from "./fixtures/idhub-handoff.mjs";

const wiki = "https://wiki.tcsbank.ru";
const callback = CALLBACK.replace(JIRA, wiki);
const config = settings({
  startUrl: wiki + "/",
  landingPaths: [wiki + "/home"],
  callbacks: [callback],
  cookieNames: ["JSESSIONID"],
});
function options(extra = {}) {
  return {
    settings: { ...config, ...extra },
    account: "fixture",
    password: "synthetic",
    requestOtp: async () => "654321",
    fetchImpl: async () => assert.fail("unexpected request"),
  };
}

test("Wiki session is isolated and only page fields leave the reader", async () => {
  const fx = fixture({
    legacy: () =>
      redirect(AUTHORIZE.replace("jira3.", "wiki."), LEGACY_COOKIES),
    authorize: () => redirect(callback + "?code=a&state=b"),
    callback: () => redirect(wiki + "/home", ["JSESSIONID=wiki-only; Path=/"]),
  });
  let starts = 0;
  const ids = ["789", "123", "456"];
  const result = await readWikiPages(ids, {
    ...options(),
    cookie: "JSESSIONID=jira",
    fetchImpl: async (url, init) => {
      assert.notEqual(new URL(url).origin, JIRA);
      const id = ids.find(
        (id) =>
          url === wiki + "/rest/api/content/" + id + "?expand=body.storage"
      );
      if (id) {
        assert.equal(init.method, "GET");
        assert.equal(init.redirect, "error");
        assert.equal(init.headers.cookie, "JSESSIONID=wiki-only");
        return json({
          id,
          title: "Test",
          body: { storage: { value: "text" } },
        });
      }
      if (url === wiki + "/") {
        starts++;
        assert.equal(init.headers.cookie, undefined);
      }
      // Translate only inside the synthetic route matcher.
      const route =
        url === wiki + "/"
          ? START
          : url === wiki + "/home"
            ? LANDING
            : url.replace(callback, CALLBACK);
      return fx.fetchImpl(route.replace("wiki.", "jira3."), init);
    },
  });
  assert.equal(starts, 1);
  assert.deepEqual(
    result,
    ids.map((id) => ({ id, title: "Test", storage: "text" }))
  );
});

test("reject cross-service settings and invalid page IDs before transport", async () => {
  const invalid = { code: "JIRA_AUTH_CONFIG" };
  for (const extra of [
    { startUrl: START },
    { callbacks: [CALLBACK] },
    { callbacks: [wiki + "/other"] },
    { landingPaths: [LANDING] },
    { idHubOrigins: [JIRA] },
    { cookieNames: ["JSESSIONID", "JiraSDSamlssoLoginV2"] },
  ])
    await assert.rejects(readWikiPages(["123"], options(extra)), invalid);
  await assert.rejects(readWikiPages(["../"], options()), invalid);
  await assert.rejects(runLogin(options()), invalid);
});
import { runProvider } from "../../scripts/t-jira-auth-provider.mjs";
import { createHash } from "node:crypto";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { join } from "node:path";

test("Wiki child checks the pin, requests OTP via IPC and projects only page data", async (t) => {
  const root = mkdtempSync(join(process.cwd(), "wiki-fixture-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const adapter = join(root, "fixture.mjs");
  const password = join(root, "fixture.txt");
  const source = `export async function readWikiPages(ids, {requestOtp}) {
    if (await requestOtp() !== "123456") throw Error();
    return ids.map(id => ({id,title:"T",storage:"S",cookie:"discard"}));
  }`;
  writeFileSync(adapter, source);
  writeFileSync(password, "synthetic");
  const wikiIds = ["1", "2", "3"];
  const config = { adapter, password, wikiIds, sha: "0".repeat(64) };
  let prompts = 0;
  const otp = async () => {
    prompts++;
    return "123456";
  };
  await assert.rejects(runProvider(config, otp), {
    detail: { stage: "provider-startup", reason: "integrity" },
  });
  assert.equal(prompts, 0);
  config.sha = createHash("sha256").update(source).digest("hex");
  assert.deepEqual(
    await runProvider(config, otp),
    wikiIds.map((id) => ({ id, title: "T", storage: "S" }))
  );
  assert.equal(prompts, 1);
});

test("reject empty, duplicate, oversized and non-string batches", async () => {
  for (const ids of [[], ["1", "1"], ["1", "2", "3", "4"], [123], ["0"]])
    await assert.rejects(readWikiPages(ids, options()), {
      code: "JIRA_AUTH_CONFIG",
    });
});
import { authorizedWikiSettings } from "../../scripts/t-jira-auth-local.mjs";
import { otpState } from "../../scripts/t-jira-auth-otp.mjs";
import { readFileSync, existsSync } from "node:fs";

test("Wiki requires an exact profile-bound service and page grant", () => {
  const ids = ["789", "123", "456"];
  const binding = "a".repeat(64);
  const grant = { service: wiki, profileSha256: binding, pages: ids };
  for (const bad of [
    undefined,
    {},
    { ...grant, service: JIRA },
    { ...grant, profileSha256: "b".repeat(64) },
    { ...grant, pages: ids.slice(1) },
    { ...grant, pages: [...ids].reverse() },
    { ...grant, passwordFile: "other" },
  ])
    assert.throws(() => authorizedWikiSettings(bad, binding, settings(), ids));
  assert.throws(() => authorizedWikiSettings(grant, binding, undefined, ids));
  const spec = authorizedWikiSettings(grant, binding, settings(), ids);
  assert.deepEqual(spec.callbacks, [callback]);
  assert.deepEqual(spec.cookieNames, ["JSESSIONID"]);
  assert.deepEqual(spec.idHubOrigins, settings().idHubOrigins);
  assert.equal(spec.startUrl, wiki + "/pages/viewpage.action?pageId=" + ids[0]);
});

test("Wiki never initializes, unpauses or rebinds OTP state", (t) => {
  const root = mkdtempSync(join(process.cwd(), "wiki-state-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const path = join(root, "otp-state.json");
  const binding = "a".repeat(64);
  const state = otpState(
    path,
    binding,
    () => {},
    () => 100000
  );
  assert.throws(() => state.requireActive());
  assert.equal(existsSync(path), false);
  for (const extra of [
    { paused: true },
    { binding: "b".repeat(64) },
    { lastIssuedAt: -1 },
    { infraFailures: 3, retryAt: 120000 },
  ]) {
    const raw = JSON.stringify({
      binding,
      paused: false,
      lastIssuedAt: 30000,
      ...extra,
    });
    writeFileSync(path, raw);
    assert.throws(() => state.requireActive());
    assert.equal(readFileSync(path, "utf8"), raw);
  }
  writeFileSync(
    path,
    JSON.stringify({ binding, paused: false, lastIssuedAt: 30000 })
  );
  state.requireActive();
  assert.throws(() => state.reserve(30000));
  state.reserve(60000);
  assert.equal(state.lastIssuedAt(), 60000);
});
