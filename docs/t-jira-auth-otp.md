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
from the encrypted profile-root file or performs one
on-demand login under the existing login lock.
A competing process gets the existing typed JIRA_AUTH_BUSY refusal rather
than a second concurrent login. Help, validate, local status and offline
comment planning do not start a login. auth-check checks only; it is not
a renewal command.

On Lenovo, `t-jira --mode bridge` commands run under the worker's strict Job
Object containment, which kills any child process when the job seals. The
durable file vault needs no standby task and keeps an unexpired session across
a normal worker restart. Only when the installed runtime still uses the legacy
memory broker, start that broker once per worker epoch, outside that job:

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
Existing pauses remain in force on upgrade. After a confirmed local startup
or storage failure, previously enabled renewal remains available. After three
consecutive infrastructure failures the next request can retry after five
minutes. Further failures renew the delay. Success resets the counter.
No timer sends credentials in the background.

### Interrupted session writes

`session-write.lock` protects the final file replacement and emergency removal
of a rejected session. A crash can leave this file in the private profile.
If writes keep returning `JIRA_AUTH_LOCAL_UNAVAILABLE`, suspend new Jira jobs
and check on Lenovo that no local command, provider or queued Jira operation
is running. A timeout alone does not establish that the lock is abandoned.
If ownership or activity is uncertain, leave it in place. Once all writers
have exited, the profile owner can remove only the abandoned
`session-write.lock`. Handle any `login.lock` separately as described below.
Keep the OTP state and reservations intact. If a denial or logout may have
been interrupted, run local `auth-close` followed by `auth-login` before
resuming jobs. Verify with `auth-check` and recover any pending write by
its original operation ID.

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
