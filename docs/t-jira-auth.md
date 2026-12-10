# Managed HTTP login on Lenovo (opt-in)

Status: opt-in slice for #211/#212. The session lifecycle, memory broker and a
shipped ID Hub provider are implemented and covered by offline fixtures. No
real login, browser-profile inspection or credential use has happened in this
change: the per-install ID Hub descriptors below were not observed here and are
never guessed. Until the reviewed provider copy, the observed descriptors and
the Lenovo acceptance below pass, the existing manual mode stays the supported
route and the only default.

## One route

- Explicitly set T_JIRA_HTTP_AUTH=managed in the local Lenovo environment used
  both by the worker and the interactive operator, with T_JIRA_AUTH_CONFIG
  pointing at the local JSON profile below. Manual mode remains unchanged and
  keeps working while this route is evaluated.
- Run t-jira auth-login --mode lenovo-local at an interactive Lenovo terminal.
  The trusted provider performs the approved login. The operator enters an OTP
  only when requested, using hidden terminal input. Login requires successful
  provider completion, the same-transport GET /rest/api/2/myself confirming
  the configured active account, and memory-broker readback.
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
  is not a claim of server-side logout. Login and close are never relayed by
  t-jira's Dell bridge. No unattended login or automatic 2FA.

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
SMB share or Dell profile. The adapter does not change Windows ACLs.

Keep the config, provider, password and broker key as direct children of
`%LOCALAPPDATA%\task-runner\jira-auth`. The config accepts exactly the keys
shown below; `idHub` is optional.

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
    "schema": "t-jira-idhub/1",
    "startUrl": "https://jira3.tcsbank.ru/<observed Jira start path>",
    "idHubOrigins": ["https://id.example.invalid"],
    "loginPage": {
      "pathname": "/<observed login pathname>",
      "account": { "selector": "<observed account field>" },
      "password": { "selector": "<observed password field>" },
      "submit": { "selector": "<observed submit control>" }
    },
    "challengePage": {
      "pathname": "/<observed code challenge pathname>",
      "code": { "selector": "<observed code field>" },
      "submit": { "selector": "<observed challenge submit>" }
    },
    "callbacks": ["https://jira3.tcsbank.ru/<observed callback path>"],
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
`JIRA_AUTH_CONFIG` when it is missing or invalid. Omit `challengePage` only if
the approved flow never presents a separate code page; other MFA is completed
by the operator in the visible browser window.

## Local browser client (reproducible, installed Edge only)

The shipped provider (`scripts/t-jira-auth-idhub.mjs`) drives the installed
Microsoft Edge through `playwright-core`. `playwright-core` never downloads a
browser; it launches the installed `msedge` channel. Pin exactly this reviewed
client and install it beside the copied provider so its module resolution stays
inside the private folder:

```powershell
$auth = Join-Path $env:LOCALAPPDATA 'task-runner\jira-auth'
npm.cmd install --prefix $auth --no-fund --no-audit --save-exact playwright-core@1.65.2
npm.cmd --prefix $auth ls playwright-core --depth=0
# expected: `-- playwright-core@1.65.2`
npm.cmd view playwright-core@1.65.2 dist.integrity
# expected: sha512-aHu9F46Mx5ha9iiB+VLZMUUtex3PBw4am9MHptc0IXaJhz++6YXsH96eEyThwCwMkIUiB8TdZcwXqnb3xKDzmA==
Test-Path 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
# expected: True
Set-Location $auth
node -e "import('playwright-core').then(m => console.log(typeof m.chromium.launch))"
# expected: function
```

Copy the provider, then pin the copy's digest. A later provider update requires
a new copy, a new digest and the same synthetic gate; changing only one of the
two refuses:

```powershell
Copy-Item -LiteralPath <checkout>\scripts\t-jira-auth-idhub.mjs -Destination (Join-Path $auth 'provider.mjs')
(Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $auth 'provider.mjs')).Hash.ToLower()
```

The pin identifies the reviewed entry file; it is not a sandbox and does not
attest its dependencies. The provider runs in a bounded child process with
discarded stdout/stderr; password and OTP are never command-line arguments and
never reach Dell.

## Shipped provider behavior and refusal boundaries

The provider starts a fresh, headed Edge through `chromium.launch({channel:
"msedge"})` plus `browser.newContext()`. That is nonpersistent by construction:
no user data directory, no existing profile, no `storageState`, no trace,
video, screenshot, download or credential/cookie file. The browser is closed
in a `finally` block.

1. It navigates only to the configured Jira `startUrl`. Jira performs its own
   redirect to ID Hub with its intact query/state. The provider never builds,
   rewrites or replays the ID Hub URL or the Jira callback.
2. Before typing anything, it requires the current page to be an exact
   configured ID Hub `https` origin plus exact pathname, with exactly one
   visible element for each account/password/submit descriptor. Any mismatch
   sends no account or password and ends in a timeout failure.
3. A code challenge is handled only when the configured `challengePage`
   origin/pathname and code/submit descriptors match; the code comes from the
   existing hidden `requestOtp` prompt and is typed only after a fresh
   descriptor check. Codes outside 6–10 digits are refused.
4. Success requires having observed a request to a configured Jira callback
   URL and holding a configured Jira landing origin+pathname. Query strings are
   preserved and ignored for matching; nothing is replayed.
5. Only cookies for the canonical `jira3.tcsbank.ru` host whose names are in
   `cookieNames` are serialized, in the configured order, with `JSESSIONID`
   required. Only the resulting header leaves the provider. `atlToken`/XSRF
   token mapping is deliberately not inferred: the observed cookie names are
   the only known contract.
6. The core then performs GET /rest/api/2/myself on the same transport, checks
   the active account, and stores the session only in the local memory broker.

Stable failures: invalid or missing descriptors refuse before any browser
launch (`JIRA_AUTH_CONFIG`); origin/path/descriptor mismatch, missing callback
or landing, invalid code and missing/foreign cookies refuse without returning
a partial session (`JIRA_AUTH_LOGIN_FAILED`). Error messages contain no
credential, OTP, cookie, page HTML or query state.

## Provider contract (owner-approved implementation required)

The provider is a separately reviewed local ES module exporting an async
login({account, password, requestOtp, settings}) function. `settings` is the
validated `idHub` block; a provider that does not need it ignores it. It must
use the authorized ID Hub login flow and return the session for the canonical
Jira HTTPS origin as {cookie, atlToken?, expiresAt?}, with expiry in Unix
milliseconds. It calls await requestOtp() only for an actual challenge. Do not
copy browser cookies from an existing profile, automate another account,
circumvent MFA or disable TLS validation. Do not implement from speculative
browser traces. Provider module and all of its dependencies are trusted local
code. A pinned SHA-256 identifies the reviewed entry file; it is not a sandbox
or proof of its dependencies.

The approved provider must itself avoid saving or logging credentials and
cookies, and clean up its own browser/process resources on cancellation.

## Volatile session and recovery

The session is held in the local memory broker; cookies and tokens are never
written by this implementation to a session file. Local clients use the
standard TLS-PSK AES-256-GCM suite on 127.0.0.1 only, with the separate
owner-protected key. No certificate-based TLS suite or plaintext fallback is
enabled for this local connection. The synchronous factory uses a captured
private subprocess pipe, not stdout/stderr or the signed queue. Broker
heartbeat and each lookup revalidate worker PID/creation time/owner, profile
binding, key and private ACLs. Expiry is bounded to eight hours or the earlier
provider expiry. A restart, config/key change, 401, or known login-page
redirect invalidates access. Unknown response shapes must not be interpreted
as successful login. No remote login URL is followed by the Jira transport.

On JIRA_AUTH_REQUIRED, run auth-login locally again, then auth-check. Retry
a read only after the check. For a write with an unknown outcome, inspect
status --op-id ORIGINAL, restore login, and resume --op-id ORIGINAL. Never
repeat confirm or create a new write to resolve an unknown outcome. If an
old plan was provably refused before dispatch, inspect its state and replan
only with a new explicit confirmation as applicable. A lost login receipt
is resolved by auth-check, not an automatic second login. The local login
lock contains no credential and prevents concurrent interactive login/close;
inspect an abandoned lock with the operator before removing it. Existing
operation journals and local structured CLI logs are reused. The broker
does not claim remote process-tree cleanup or protection against memory
dumps of the trusted host.

## Verification and handoff

Offline (no Edge, Playwright, network, credentials or browser profile):
node --test tests/t_jira/auth-idhub.test.mjs tests/t_jira/auth-lifecycle.test.mjs
tests/t_jira/auth-broker.test.mjs tests/t_jira/auth-cli.test.mjs
tests/t_jira/auth-recovery-store.test.mjs. The ID Hub fixture drives the full
synthetic happy path (login page, code challenge, callback, landing, cookie
header) and the refusal boundaries (wrong origin/path/field, foreign challenge,
invalid code, missing callback/landing/cookie, invalid settings).
Run node scripts/t-jira-auth-eval.mjs [prior-eval.json] explicitly for
a synthetic five-step lifecycle/recovery comparison. It counts calls,
verified steps and writes without contacting corporate endpoints.

Required Lenovo acceptance before enabling the mode as default:

1. With the operator, confirm the sanctioned ID Hub flow and record only the
   exact origins, pathnames and field descriptors needed by `idHub` (never
   passwords, OTPs, cookies, HTML or raw logs). Copy/pin the provider and
   verify the pinned `playwright-core` install above.
2. On the exact PR revision, verify Windows ACL/CIM, broker start and local
   child IPC under the actual worker account, actual login/check and reuse
   across separate CLI calls from Lenovo and Dell. Record only revision,
   outcome, verified status and sanitized errors. Verify logout/expiry and
   normal worker restart require a new explicit login.
3. On an authorized disposable Jira issue, verify interrupted-write readback
   with the original operation ID and no second dispatch. Verify the complete
   affected selector, repository tests, and independent review. The live
   criterion and the approved provider remain open until this evidence exists.

Remaining live inputs are exactly: the observed ID Hub origin/pathnames and
field descriptors, the Jira start/callback/landing pathnames, the configured
account, the operator-owned password file, broker port/key, worker PID file,
and the recorded provider/`playwright-core` digests.
