# Shipped provider behavior and refusal boundaries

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

Return to [managed HTTP login](t-jira-auth.md).
