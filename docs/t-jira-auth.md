# Managed HTTP login on Lenovo (opt-in)

Status: opt-in slice for #211/#212/#214. The session lifecycle, durable
owner-only readable session file, legacy memory broker and direct-HTTP ID Hub
provider are implemented and covered by offline fixtures. No real login,
credential use or corporate request has happened in this change. Until the
reviewed provider, the observed profile and the Lenovo acceptance below pass,
manual mode stays the only default.

## One route

- Explicitly set T_JIRA_HTTP_AUTH=managed in the local Lenovo environment used
  both by the worker and the interactive operator, with T_JIRA_AUTH_CONFIG
  pointing at the local JSON profile below. Manual mode remains unchanged and
  keeps working while this route is evaluated.
- Run t-jira auth-login --mode lenovo-local at an interactive Lenovo terminal.
  The trusted provider performs the approved login. The default operator enters an OTP
  only when requested, using hidden terminal input. Login requires successful
  provider completion, the same-transport GET /rest/api/2/myself confirming
  the configured active account, and local session-store readback.
- Run t-jira auth-check --mode bridge from Dell (or --mode lenovo-local on
  Lenovo). It repeats the same safe account read. No credential travels in the
  signed job or result; only outcome/verified/expiresAt or a typed error.
- Ordinary Jira commands reuse the same HTTP transport with the managed
  session. The default remains manual; explicit managed mode selects the HTTP
  reader as well as HTTP writes. An explicitly conflicting Spirit reader
  refuses, not falls back. Existing manual/Spirit selection otherwise stays
  unchanged. When the separate #209 executor migration lands, integrate the
  managed mode at its shared HTTP executor factory before merging this PR.
- Run t-jira auth-close --mode lenovo-local to clear the local session. This
  is not a claim of server-side logout. An unconfirmed login and every close
  are never relayed by t-jira's Dell bridge; the only relayed login is the
  explicit once-only recovery of a pre-upgrade pause with
  `--confirm-legacy-pause`. For opt-in, approved TOTP enrollment and on-demand
  renewal, see [local OTP setup](t-jira-auth-otp.md). Without it, login is interactive.

## Local profile and custody

Create a private folder under %LOCALAPPDATA%\task-runner\jira-auth on Lenovo
using the same Windows account as the running worker. Protect the folder,
config, provider, password and broker key from other users. The local adapter
checks resolved local fixed-drive paths, ownership and DACL allow entries
(current user, SYSTEM, local Administrators only; null DACL refused). Admins,
the operating system and code running as the same user remain trusted; this
is not a sandbox against malicious code in that account. The worker's
owner-protected worker.pid from the normal launcher is required and must be
outside the shared folder/queue. No copying secrets into a checkout, queue,
SMB share or Dell profile. The adapter does not change Windows ACLs on the
profile files.

The managed session is separate from the profile. The storage module creates
`<user Documents>\performance\task-runner\jira-auth` when needed and resets its
DACL to the current user alone before writing `session.txt`; it refuses a
linked directory, a linked session file and any Git-backed path. Do not
pre-create that directory as a junction or inside a checkout.

Keep the config, provider, password and broker key as direct children of
`%LOCALAPPDATA%\task-runner\jira-auth`. The config accepts exactly the keys
shown below; `idHub` is optional, and the optional `otp` block is documented separately.

Generate an independent 32-byte random local broker key **once**, after the
owner has created the private folder. For example, from that folder:
node -e "require('node:fs').writeFileSync('broker.key',require('node:crypto').randomBytes(32),{flag:'wx'})".
Do not reuse the LAN signing key. Keep the key and password files local,
owner-protected and unshared. Password file is UTF-8, one line, optional
trailing newline. The key is an access capability, not a Jira session.

Example (all paths and identity placeholders must be replaced with actual
Lenovo facts; loginPages are exact HTTPS origin+pathname values observed
during the approved login, not guessed):

```json
{
  "schema": "t-jira-auth-config/1",
  "account": "<observed Jira login>",
  "providerFile": "C:/Users/OWNER/AppData/Local/task-runner/jira-auth/provider.mjs",
  "providerSha256": "<reviewed provider SHA-256>",
  "passwordFile": "C:/Users/OWNER/AppData/Local/task-runner/jira-auth/password.txt",
  "brokerKeyFile": "C:/Users/OWNER/AppData/Local/task-runner/jira-auth/broker.key",
  "brokerPort": 47193,
  "workerPidFile": "C:/Users/OWNER/AppData/Local/task-runner/worker-state/worker.pid",
  "loginPages": ["https://id.example.invalid/observed-login-path"],
  "idHub": {
    "schema": "t-jira-idhub/2",
    "startUrl": "https://jira3.tcsbank.ru/<observed Jira start path>",
    "idHubOrigins": ["https://twork.tbank.ru"],
    "apiBasePath": "/auth",
    "loginPath": "/<observed ID Hub login page pathname>",
    "callbacks": ["https://jira3.tcsbank.ru/plugins/servlet/samlsso/oidc"],
    "landingPaths": ["https://jira3.tcsbank.ru/<observed landing path>"],
    "cookieNames": [
      "JSESSIONID",
      "JiraSDSamlssoLoginV2",
      "atlassian.xsrf.token"
    ]
  }
}
```

Pick an unused local port. An occupied port or incorrect key refuses; no
foreign process is stopped. Keep normal corporate CA validation enabled.
If the worker already runs, provision its environment through the documented
launcher and restart it normally before the first managed login.

`idHub` is optional in the profile because a different owner-reviewed provider
may not need it. The shipped provider requires it and refuses with
`JIRA_AUTH_CONFIG` when it is missing or invalid. The shipped provider accepts
one profile schema; a previous selector-based `t-jira-idhub/1` block refuses
and must be replaced, not translated. It supports only the password step, the
TOTP step, the observed legacy cookie handoff, the confirmed-Totp login
re-entry and completion; every other step stops the login without a retry.

## Direct HTTP client (no browser)

The shipped provider (`scripts/t-jira-auth-idhub.mjs`) uses Node's built-in
HTTPS/fetch only. It needs no `playwright-core`, no installed browser and no
browser profile. It imports the reviewed `t-jira-auth-cookies.mjs` and
`t-jira-auth-forms.mjs` siblings by name, so copy all three beside the profile,
then pin the entry copy's digest. A later provider update requires new copies
and a new digest; changing only the digest refuses:

```powershell
$auth = Join-Path $env:LOCALAPPDATA 'task-runner\jira-auth'
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-idhub.mjs -Destination (Join-Path $auth 'provider.mjs')
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-cookies.mjs -Destination $auth
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-forms.mjs -Destination $auth
(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $auth 'provider.mjs')).Hash.ToLower()
```

The pin identifies the reviewed entry file; it is not a sandbox and does not
attest the local Node runtime or the two sibling modules. Keep the private
folder owner-protected: sibling code is trusted local code with the same
custody as the entry. The provider runs in a bounded child process with
discarded stdout/stderr; password and OTP are never command-line arguments and
never reach Dell.

## Shipped provider behavior and refusal boundaries

The provider makes only direct HTTPS requests. There is no browser process, no
installed profile, no storage export, no fingerprint identifier and no
cookie/credential file. Jira, ID Hub and legacy-SSO cookies are separate
in-memory scopes, and no cookie is written to disk by the provider.

1. It requests only the configured Jira `startUrl`, then follows first-party
   `https` redirects to the configured ID Hub origin. It requires the exact
   configured login page pathname with an HTML body. Jira's redirect query
   (including `returnUrl`, `acr_values`, `max_age`) is preserved and never
   rebuilt.
2. It calls POST `<apiBasePath>/api/login/get-state` and POST
   `<apiBasePath>/api/login/request` with `application/json`, forwarding the
   captured `returnUrl`, `registration_uri`, `acr_values` and `max_age` plus the
   server `loginStateId` and `currentStep`. It does not synthesize the browser
   fingerprint identifier; a server that requires one stops the login.
3. The password action is `EnterPassword`. An OTP prompt happens only when the
   server returns the `Totp` step with the `EnterTotp` action; exactly six
   digits from the existing `requestOtp` callback become `totpCode`. The
   observed control auto-submits on the sixth digit. SMS, FIDO, cooldown,
   device-proof, enrollment and unknown steps stop before another request.
4. A password/TOTP success is the `Complete` step with a server `redirectUrl` on
   the configured ID Hub origin. The following response chooses the proven
   completion: either the pinned Jira OIDC `form_post` described in point 6, or
   the observed first-party legacy cookie handoff. The handoff page must carry
   exactly one POST form whose action is exactly
   `https://twork.tinkoff.ru/auth/cookie/set` with no query or fragment, and
   exactly one hidden `SetCookieModel` field. Extra forms, fields, duplicates,
   another action, a script or a non-hidden control refuse. The provider sends
   only that field (no cookie, no XSRF header) to that exact HTTPS URL with
   method POST. The legacy host is never a password, OTP or API origin.
5. The handoff response must be exactly 302 with 1..32 `Set-Cookie` lines and a
   `Location` of exactly the configured modern origin plus
   `/auth/connect/authorize/callback`. Its query keys must be the observed OIDC
   set (`response_type`, `scope`, `client_id`, `state`, `redirect_uri`,
   `response_mode`, `nonce`), each once; `state` and a `redirect_uri` pinned to a
   configured Jira callback are required. Values are forwarded, never rebuilt;
   legacy cookies stay in their own jar and are sent only to the legacy host.
6. The authorize callback is requested with modern cookies only. The observed
   answer is 302 to the exact configured login path with only a `returnUrl`
   query key. That `returnUrl` must be the same authorize callback the handoff
   produced: either an absolute HTTPS URL or the observed root-relative path on
   the configured modern origin, with the same `state`, `nonce`, `client_id`
   and pinned `redirect_uri`. Network-path (`//host`), a backslash, another
   origin or path, and altered or missing context refuse; the raw string is
   forwarded unchanged to get-state and the TOTP request. That re-entry happens
   at most once per login and only after the handoff. On re-entry the provider
   calls get-state with modern cookies and XSRF and accepts only the confirmed
   `Totp` step with `EnterTotp`: it calls the existing `requestOtp` callback
   and submits `totpCode`.
   It never repeats the password. Any other state (including `LoginPassword`,
   `Complete`, SMS, FIDO, cooldown or an unknown step), a second login redirect,
   an extra query key, a foreign `returnUrl`, or a third handoff stops the
   login. After the re-entry OTP a fresh server response may serve the handoff
   form once more or continue to the Jira callback. That second bridge form is
   posted exactly as in point 5, and its answer must repeat the authorize
   request already validated for the re-entry: the same configured modern
   origin, the exact `/auth/connect/authorize/callback` path (absolute HTTPS or
   the root-relative form, which is resolved against that modern origin only
   because the re-entry proved it), and the same `state`, `nonce`, `client_id`
   and pinned `redirect_uri`. No key outside the return set is accepted, and
   `acr_values` is accepted only when it repeats the authenticated re-entry
   value. A mismatch, an unknown or repeated query key, a foreign origin or path
   and an absent `Location` each stop the login under a distinct fixed reason.
7. Jira completion accepts exactly one pinned target shape: the direct callback
   (configured `https` origin and pathname, query supplied by the server) or the
   OIDC `form_post` to that callback with `code` and `state`. Any other form
   count, method, action, input or body shape refuses.
8. Only cookies for the canonical `jira3.tcsbank.ru` host whose names are in
   `cookieNames` are serialized, in the configured order, with `JSESSIONID`
   required. Only the resulting header leaves the provider. Jira cookies are
   never sent to ID Hub or the legacy host, and ID Hub/legacy cookies are never
   sent to Jira. `atlToken`/XSRF token mapping is deliberately not inferred: the
   observed cookie names are the only known contract.
9. The core then performs GET /rest/api/2/myself on the same transport, checks
   the active account, and stores the session in the local session store: the
   owner-only readable JSON file authenticated by the profile key.

Stable failures: invalid or missing settings refuse before any request
(`JIRA_AUTH_CONFIG`); origin/path mismatch, unknown step or redirect, invalid
code, malformed form or handoff, a foreign bridge target, an unexpected
handoff status or cookie count, and missing/foreign cookies refuse without
returning a partial session (`JIRA_AUTH_LOGIN_FAILED`). Error messages contain
no credential, OTP, cookie, form value, response body or query state.

A `JIRA_AUTH_LOGIN_FAILED` receipt also names the stage it stopped at in
`error.stage`, an allowlisted `error.reason`, and the observed `error.httpStatus`
when a response had one. Stages are `provider-startup`, `jira-redirect`,
`idhub-state`, `idhub-password`, `otp-request`, `otp-action`, `form-post`,
`handoff` for the first bridge answer, `handoff-reentry` for the second bridge
answer after the re-entry OTP, `handoff-follow` for the redirects that follow an
accepted second answer, `reentry`, `jira-callback`, `jira-landing`, `cookies`,
and `proof` for the account verification that follows a provider login. The
second-handoff refusals use the distinct fixed reasons `handoff-missing`,
`handoff-boundary`, `handoff-query` and `handoff-context`. They are fixed
codes validated against that exact list at both ends of the provider IPC: a
child may send only one of them, the core re-validates it, and the CLI emits
only those fields.
Server text, error message, URL or query, body, account, profile value, cookie
and secret never travel in them, and a provider that reports nothing
recognizable (or sends a malformed message) still fails generic with no stage.
Diagnose with these codes and the local setup in this document; do not expect a
server's own wording.

## Provider contract (owner-approved implementation required)

The provider is a separately reviewed local ES module exporting an async
login({account, password, requestOtp, settings}) function. `settings` is the
validated `idHub` block; a provider that does not need it ignores it. It must
use the authorized ID Hub login flow and return the session for the canonical
Jira HTTPS origin as {cookie, atlToken?, expiresAt?}, with expiry in Unix
milliseconds. It calls await requestOtp() only for an actual challenge. Do not
copy cookies from an existing browser profile, synthesize device/fingerprint
fields, automate another account, circumvent MFA or disable TLS validation. Do
not implement from speculative traces. Provider module and all of its
dependencies are trusted local code. A pinned SHA-256 identifies the reviewed
entry file; it is not a sandbox or proof of its dependencies.

The approved provider must itself avoid saving or logging credentials and
cookies, and clean up its own sockets and process resources on cancellation.

## Durable session and recovery

The Windows default is a durable, readable session file: the sibling
`scripts/t-jira-auth-storage.mjs` resolves
`<user Documents>\performance\task-runner\jira-auth\session.txt`, creates that
directory when it is missing and applies a strict current-user-only DACL before
any plaintext is written. The file is owned by the current user; no inherited or
foreign allow entry is kept. A linked directory, a linked `session.txt`, a path
containing `.git`, or a path below an existing Git worktree is refused. The
adapter also validates worker PID/creation time/owner, profile binding, key and
the broader profile-root ACL, then binds the record to a stable profile epoch, so
a normal worker restart keeps an unexpired session. Expiry stays bounded to eight
hours or the earlier provider expiry; a profile/config/key change, a 401 or a
known login-page redirect invalidates access, and `auth-close` clears the file.
Cookies and tokens never reach a checkout, the queue, SMB, Dell or a log.

Session files contain readable JSON. A domain-separated HMAC-SHA256 with the
profile key authenticates the record, binding and expiry. Anyone who can read
the file can use the cookie. Keep it out of backups and cloud sync.
The writer checks the empty temporary file DACL before writing, flushing
and renaming it. Save and close remove interrupted temporary files.
Malformed or modified records return JIRA_AUTH_REQUIRED. No cookies are
imported from session.aesgcm, the memory broker or jira-cookie.txt.
On upgrade an enabled profile can renew on demand. A paused profile needs
a successful local auth-login. Locks and permits stay in the profile root.

Unknown response shapes must not be interpreted as successful login, and no
remote login URL is followed.

Without approved OTP renewal, on JIRA_AUTH_REQUIRED run auth-login locally again, then auth-check. Retry
a read only after the check. For a write with an unknown outcome, inspect
status --op-id ORIGINAL, restore login, and resume --op-id ORIGINAL. Never
repeat confirm or create a new write to resolve an unknown outcome. If an
old plan was provably refused before dispatch, inspect its state and replan
only with a new explicit confirmation as applicable. A lost login receipt
is resolved by auth-check, not an automatic second login. The local login
lock contains no credential and prevents concurrent interactive login/close;
inspect an abandoned lock with the operator before removing it. Existing
operation journals and local structured CLI logs are reused. Neither store
claims remote process-tree cleanup or protection against memory
dumps of the trusted host.

## Verification and handoff

Offline (no browser, network, credentials or corporate endpoint):
`node --test tests/t_jira`. The fixtures cover the real Windows ACL path,
owner-only tightening, linked/Git path refusals, cross-process restart,
readable JSON/HMAC round-trip, wrong-key/foreign-binding/tamper/legacy
refusals, the full synthetic ID Hub happy path and refusal boundaries,
per-host cookie scoping, the observed legacy bridge, the bounded login re-entry,
the two-handoff answers with their fixed stage/reason refusals, and hostile
form/origin/status cases. Run node scripts/t-jira-auth-eval.mjs [prior-eval.json]
explicitly for a synthetic five-step lifecycle/recovery comparison; it counts
calls, verified steps and writes without contacting corporate endpoints.

### Before requesting an interactive 2FA code

Before an agent asks the operator to enter an interactive TOTP/2FA code, it
must confirm both facts on the exact Lenovo revision being checked:

1. That revision reaches the real TOTP request on the approved flow: a local
   `auth-login` reaches the `Totp`/`EnterTotp` prompt on Lenovo, the operator
   sees the prompt in the Lenovo terminal only, and no code was requested or
   relayed beforehand. Record only the revision, outcome and sanitized
   `error.stage`/`error.reason` if it stops earlier.
2. The same revision passes the offline post-2FA transition fixtures:

   ```powershell
   node --test tests/t_jira/auth-idhub.test.mjs `
     tests/t_jira/auth-idhub-handoff.test.mjs `
     tests/t_jira/auth-idhub-handoff-refusal.test.mjs `
     tests/t_jira/auth-diagnostic.test.mjs
   ```

   These cover the root-relative re-entry `returnUrl`, the second handoff
   after the re-entry TOTP, and the fixed stage/reason diagnostics.

If either proof fails, or the login stops before the TOTP request, do not ask
for a code: update the reviewed provider copies and pin the new digest first.
The interactive code is entered only in the Lenovo terminal, never through
Dell, a queue job, a chat message or a file.

Required Lenovo acceptance before enabling the mode as default:

1. With the operator, confirm the sanctioned ID Hub flow and record only the
   exact origins, `apiBasePath`, login-page pathname, start/callback/landing
   pathnames and cookie names needed by `idHub` (never passwords, OTPs,
   cookies, HTML or raw logs). Copy and pin the provider as above.
2. On the exact PR revision, verify Windows ACL/CIM, vault start and local
   child IPC under the actual worker account, actual login/check and reuse
   across separate CLI calls from Lenovo and Dell. Record revision, outcome,
   verified status and sanitized errors. Verify logout/expiry still need a new
   explicit login, while the owner-only readable session file keeps an unexpired
   session across a normal worker restart. For the opt-in, follow the OTP
   procedure.
3. On an authorized disposable Jira issue, verify interrupted-write readback
   with the original operation ID and no second dispatch. Verify the complete
   affected selector, repository tests, and independent review. The live
   criterion and the approved provider remain open until this evidence exists.

Remaining live inputs are exactly: the observed ID Hub login-page pathname, the
Jira start/callback/landing pathnames, the configured account, the
operator-owned password file, legacy broker port/key (still required for
profile compatibility), worker PID file, and the recorded provider digest. For the current deployment, `https://twork.tbank.ru` with SPA
`apiBasePath` `/auth`, the legacy bridge action
`https://twork.tinkoff.ru/auth/cookie/set` with one `SetCookieModel` field, the
modern authorize callback path `/auth/connect/authorize/callback`, and the
login re-entry `/auth/spa/login?returnUrl=...` whose decoded `returnUrl` was a
root-relative same-origin authorize path were observed with sanitized signed
receipts; the per-install values still come from the Lenovo observation,
never from this document. The first bridge answer was observed as an absolute
seven-key authorize URL; the re-entry `returnUrl` was observed root-relative
with the same identity plus `acr_values`. A second, post-re-entry bridge
`Location` has not been observed, so it is accepted only under the strict
repeat contract above. If the real server requires a browser fingerprint
identifier, returns a step other than `LoginPassword`, `Totp` or `Complete`, or
answers the handoff or re-entry with any shape outside the above, the login
stops and must be reviewed live.
