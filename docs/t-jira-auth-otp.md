# Local TOTP binding and on-demand Jira login (#214)

MVP extends [managed HTTP login](t-jira-auth.md), not a new CLI or IdP
protocol. Use the existing owner-approved ID Hub provider and local worker
account. There is no DPAPI, browser, Spirit fallback, or OTP-export command.

## One-time setup on Lenovo

1. Obtain the TOTP enrollment URI through the approved ID Hub enrollment
   process. Do not copy the enrollment URI, seed, QR, password, OTP, cookies
   or broker key to Git, chat, logs, the signed queue, Dell, or any shared
   directory. Repository visibility is not a credential store.
2. Keep the decoded enrollment URI as one UTF-8 line in an owner-protected
   local file named otp.uri in the existing %LOCALAPPDATA%\\task-runner\\jira-auth
   folder. Use the same fixed-drive and owner/DACL restrictions as the
   existing profile. This is not DPAPI and does not change Windows ACLs.
3. Add this optional block to the existing local t-jira-auth-config/1
   descriptor (replace only placeholders with the actual enrollment metadata):

```json
{
  "otp": {
    "file": "C:/Users/OWNER/AppData/Local/task-runner/jira-auth/otp.uri",
    "issuer": "<observed issuer>",
    "label": "<observed account label>"
  }
}
```

This is a non-secret configuration example, not a complete profile or
enrollment URI. The file, issuer and label must be explicit; idHub remains
required for the OTP opt-in. URI must be TOTP, six digits, a canonical
unpadded uppercase Base32 seed (at least 128 bits), SHA1/SHA256/SHA512 and
a 15–60 second period. Do not infer the binding from the displayed code.
If the approved enrollment does not fit this contract, stop and review the
actual non-secret parameters. Maintain normal host time synchronization.

4. Deploy the reviewed revision through the normal installed-runtime rollout.
   Run `t-jira auth-login --mode lenovo-local` once locally to verify the
   binding through the approved provider and the configured active Jira
   account. This is the activation step; merely adding a profile is not
   sufficient to authorize unattended login. Run auth-check to verify it.
   Do not send the URI or codes as CLI arguments.

## Runtime contract

Without otp, the manual path stays unchanged. With otp and verified local
activation, a network-backed command gets the existing valid local session
from the owner-only readable session file under
`Documents\performance\task-runner\jira-auth\session.txt` or performs one
on-demand login under the existing login lock.
A competing process gets the existing typed JIRA_AUTH_BUSY refusal rather
than a second concurrent login. Help, validate, local status and offline
comment planning do not start a login. auth-check checks only; it is not
a renewal command.

On Lenovo, `t-jira --mode bridge` commands run under the worker's strict Job
Object containment, which kills any child process when the job seals. The
readable owner-only session file needs no standby task and keeps an unexpired
session across a normal worker restart. Only when the installed runtime still
uses the legacy memory broker, start that broker once per worker epoch, outside
that job:

```
$env:T_JIRA_AUTH_CONFIG='<profile>'
node <installed-t-jira>/t-jira-auth-local.mjs --broker-standby
```

The empty standby broker then serves `replace`, `load`, `clear` and
`invalidate` over localhost TLS-PSK, so on-demand OTP login and recovery store
and reuse sessions without forking a `--broker-child` inside a worker job. It
exits on its own when the worker epoch ends and never persists a credential.

When that broker is registered as the existing `task-runner-jira-standby`
scheduled task, a readiness check can keep reporting `Ready` after a worker
epoch while the task is not serving; `Ready` is definition-level readiness and
not execution proof. Recovery is one explicit operator-authorized command on
Lenovo, `Start-ScheduledTask -TaskName task-runner-jira-standby`, never a start
from Dell, the signed queue, or a worker job, and never a second standby. Then
re-verify readiness and run `auth-check`, keep managed requests serial, and
recover unknown work by its original op-id without a new write; see
[t-jira](t-jira.md#standby-broker-recovery-after-a-worker-epoch).

OTPAuth 9.6.0 (MIT, upstream minified Node distribution, original blob
1d2e2ed68e9b50531266bb54bf7d400ee92144dd; source-map comment omitted, full
license appended) is shipped as a t-jira root module, so the existing
installed-runtime manifests include it. No npm installation at runtime.
The existing provider callback is used only for the already validated
Totp challenges. Up to two requests per login; codes are generated only
within a fresh reserved interval with at least five seconds remaining.

The private `otp-state.json` holds the profile digest, pause flag, last
reserved time and optional failure count and retry time. The login lock
serializes updates. First activation, changed bindings, an explicit close
and rejected or uncertain credential attempts require local `auth-login`.
Existing pauses remain in force on upgrade; a pause recorded before this
revision may be resumed once by the explicitly confirmed recovery
`auth-login --confirm-legacy-pause` (see
[single-use recovery](t-jira-auth-otp.md#single-use-recovery-of-a-pre-upgrade-pause)).
After a confirmed local startup
or storage failure, previously enabled renewal remains available. Network and
timeout failures, including provider timeouts and proof transport errors,
also restore renewal instead of setting the durable pause, so a later request
can retry once the network returns. Real credential, OTP, form, proof, binding
and explicit close failures still pause renewal. After three
consecutive infrastructure failures the next request can retry after five
minutes. Further failures renew the delay. Success resets the counter.
No timer sends credentials in the background.

The claim record is durable before the pause it covers. A new login attempt or
an explicit close records it first and writes the pause second, so a failed
pause write can never leave a pause that still looks like a pre-upgrade one; a
claim that already exists is re-validated and any malformed record fails closed.

Only confirmed migration checks profile and enrollment file creation, change and modification times
against the last reserved step. Newer or missing metadata fails closed.
Timestamps cannot establish historical seed identity. For a rotated enrollment
verify the current file locally, retain both OTP state and the claim, then run
`auth-login --mode lenovo-local`. This preserves the time-step reservation.
Issuer, label, profile and owner-only ACL checks still apply.

Every stored session requires an empty `session-valid-<digest>` file in
the protected profile. A denial removes that session?s file even when the
disk quota prevents new writes. If revocation itself fails, stop new jobs,
repair profile access, run local `auth-close` and verify clearance before
logging in again. Never recreate these files by hand.

An abandoned lock requires
inspection; do not remove it automatically. If persisting the pause fails
during auth-close, the session file is still cleared (or a clear failure is
reported), and the login lock is deliberately retained. Automatic and
explicit login are blocked with JIRA_AUTH_BUSY until the operator inspects
the lock, confirms session removal and repairs the protected state with
the pause set and last reservation preserved. Only then, with no active
lock owner, may the operator remove the retained lock and run local
auth-login explicitly.

An explicit read can renew once and repeat only a GET/HEAD rejected for
authorization. No mutation, confirm, write plan, or ambiguous outcome is
replayed. Recover the original op-id with status/resume; resume is readback.
A second denial or failed renewal returns the typed failure. There is no
background login loop. The approved provider, proof, origin/TLS gates,
manual path and broker boundaries remain in force.

## Single-use recovery of a pre-upgrade pause

A pause recorded by a revision before this one has no claim record. Only such a
pause may be resumed once by an explicit operator confirmation:

```text
t-jira auth-login --mode bridge --confirm-legacy-pause
```

The installed Dell launcher routes that one command over the existing signed
transport; the same flag works locally with `--mode lenovo-local`. The request
carries only the confirmation flag: no password, OTP, enrollment URI, profile
path, cookie or other profile input crosses the queue, and Lenovo runs the
unchanged managed login and same-transport account proof. This is not a new
transport and it does not relax the origin, TLS, provider, proof, worker or
confirmation gates.

Under the login lock, confirmed recovery requires an OTP profile. It checks
the readable session file and then the legacy broker without starting it.
An active session or a store error stops recovery before pause eligibility is
checked. The stored pause must match the profile and have a positive
`lastIssuedAt` and no previous claim. Enrollment validation follows the claim,
so a preflight failure also consumes this attempt.

The single use is the private create-only `legacy-pause.json` beside
`otp-state.json`. It stores only the schema and a timestamp, no credential or
binding, and is written under the lock before the provider runs. A replay is
refused even when the first attempt failed, was interrupted, or a later
`auth-close` paused the profile again. Every new pause and every new login
attempt of this revision records the same claim before that pause is written,
so an explicit close and a failed attempt are never legacy-recoverable, even if
the pause write itself fails.

Refusals stay typed and sanitized: `JIRA_AUTH_PAUSED` for an ineligible,
already spent or unnecessary recovery, `JIRA_AUTH_CONFIG` for a manual or
unavailable profile and `JIRA_AUTH_LOCAL_UNAVAILABLE` for corrupt or
unreadable local state. There is no automatic retry and no fallback to a local
profile from the bridge. An unconfirmed `auth-login --mode bridge` and any
`auth-close` through the bridge stay refused; the ordinary local
`auth-login --mode lenovo-local` remains the recovery path in every case.

Focused offline coverage: `node --test tests/t_jira/auth-legacy-pause.test.mjs`
(state and manager contract) and the confirmed/unconfirmed bridge routing tests
in `tests/t_jira/auth-cli.test.mjs`. Live Lenovo acceptance still requires the
real binding and an actual pre-upgrade state file.

## Before requesting an interactive 2FA code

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

## Verification

Run the exact affected test plan. Focused offline contract:
`node --test tests/t_jira/auth-otp.test.mjs`.
The public RFC test vector and synthetic responses are not real credentials.
The existing ID Hub, lifecycle, broker, CLI, recovery and package fixtures
remain applicable. Run `node scripts/t-jira-auth-auto-eval.mjs` explicitly
for the short agent lifecycle/recovery score. Native Lenovo ACL, worker
restart, installed runtime, real approved enrollment, both possible TOTP
challenges, safe readback and original-op-id recovery remain mandatory
live acceptance after the owner supplies the binding. Record only revision,
verified state, counts and typed reasons; never the QR/URI, codes or cookie.
