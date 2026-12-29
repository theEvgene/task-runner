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
  are never relayed by t-jira's Dell bridge; bridge login requires explicit profile activation below or the
  explicit once-only recovery of a pre-upgrade pause with
  `--confirm-legacy-pause`. For opt-in, approved TOTP enrollment and on-demand
  renewal, see [local OTP setup](t-jira-auth-otp.md). Without it, login is interactive.

## Signed activation of a new TOTP profile

For an approved new or changed managed Lenovo profile with local TOTP, use
`t-jira auth-login --mode bridge --activate-profile --expected-profile-sha256 <digest>`.
Use the reviewed lowercase SHA-256 of the exact local config bytes. Send no
profile contents or credentials. The worker verifies the digest and provider pin,
requires local OTP issuance, verifies the active Jira account and saves the session.
The login lock protects a create-only `activation-<digest>.json` claim in the
private profile directory. A failed attempt spends that digest. Existing matching
state, including a deliberate close, requires local login or applicable legacy recovery.
After a lost receipt use auth-check and inspect the original job. Never resubmit
activation or delete a claim to retry.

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
browser profile. It imports the reviewed `t-jira-auth-cookies.mjs`,
`t-jira-auth-settings.mjs` and `t-jira-auth-forms.mjs` siblings by name, so copy all four beside the profile,
then pin the entry copy's digest. A later provider update requires new copies
and a new digest; changing only the digest refuses:

```powershell
$auth = Join-Path $env:LOCALAPPDATA 'task-runner\jira-auth'
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-idhub.mjs -Destination (Join-Path $auth 'provider.mjs')
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-cookies.mjs -Destination $auth
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-settings.mjs -Destination $auth
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-forms.mjs -Destination $auth
(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $auth 'provider.mjs')).Hash.ToLower()
```

The pin identifies the reviewed entry file; it is not a sandbox and does not
attest the local Node runtime or the three sibling modules. Keep the private
folder owner-protected: sibling code is trusted local code with the same
custody as the entry. The provider runs in a bounded child process with
discarded stdout/stderr; password and OTP are never command-line arguments and
never reach Dell.

See [provider behavior and refusal boundaries](t-jira-auth-provider.md) for the approved redirects, OTP steps and diagnostic codes.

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

Before requesting an interactive 2FA code, follow
[the 2FA preflight](t-jira-auth-otp.md#before-requesting-an-interactive-2fa-code).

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
