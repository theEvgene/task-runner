# Managed Wiki reads on Lenovo

Use a clean Windows Node process on the approved Lenovo with the existing
T_JIRA_AUTH_CONFIG and managed worker. Follow t-jira-auth.md for private
ACLs and runtime restrictions. No diagnostic flags, TLS overrides, inherited
Jira credentials, browser cookies, bridged plaintext, scheduled retries or separate
Wiki password or OTP profile are supported.

1. Review the patched t-jira-auth-idhub.mjs and its settings, cookie and form siblings.
   The managed providerFile must expose readWikiPages and runLogin. Follow
   the existing managed provider upgrade procedure and pin the exact entry
   bytes with providerSha256. Siblings remain separately trusted. Changing
   the entry pin changes the profile binding. Complete the normal authorized
   Jira login separately before enabling Wiki. Never edit, delete, copy or
   reseed OTP state to enable a read. Automatic OTP requires an active,
   previously used matching binding outside cooldown. Interactive profiles
   require a masked TTY prompt.
2. Confirm the managed ID Hub origins, API prefix and login path also serve
   Wiki, the OIDC callback is /plugins/servlet/samlsso/oidc, the landing
   path is /pages/viewpage.action and JSESSIONID suffices for REST reads.
   These assumptions have only been tested offline.
3. To authorize this managed profile, place an owner-only UTF-8 wiki-read.json
   beside the profile in %LOCALAPPDATA%\task-runner\jira-auth. Use the
   lowercase SHA-256 of the entire final config file (Get-FileHash -LiteralPath
   $env:T_JIRA_AUTH_CONFIG -Algorithm SHA256). Replace all three placeholders
   with the approved decimal page IDs. Order matters.

```json
{
  "service": "https://wiki.tcsbank.ru",
  "profileSha256": "<64 lowercase hex characters>",
  "pages": ["<firstId>", "<secondId>", "<thirdId>"]
}
```

4. From an approved local .mjs consumer in the repository root, run the
   following with node and the same three approved strings.

```js
import { managedWikiPages } from "./scripts/t-jira-auth-local.mjs";
const pages = await managedWikiPages(["<firstId>", "<secondId>", "<thirdId>"]);
```

The ordered result contains only id, title and storage. Treat storage as
untrusted data. Keep it in memory and out of logs. One explicit attempt
uses the shared login lock and OTP interval reservations. A fresh child
keeps Wiki cookies in memory and rejects REST redirects and bodies above
8 MiB per page. Failure discards the batch. Remove the grant to disable
future reads. Missing or stale grants leave the profile Jira-only.

## Rendered page fallback

The encrypted export explicitly passes
`{ htmlFallback: true }` to managedWikiPages. Default reads remain REST-only.
Only a REST 404 enables the same granted ID at the fixed Wiki viewpage URL.
An exact landing URL can supply that view. New GETs use only the scoped Wiki
session cookie and forbid redirects. Each HTML response must be HTTP 200,
text/html, at most 8 MiB and contain matching ajs-page-id, nonblank
ajs-page-title and visible text inside a closed main-content div. The
returned rendered fragment uses html in place of storage and remains untrusted.

Deploy reviewed siblings t-jira-auth-html.mjs and t-jira-auth-html.py beside
the newly pinned provider. Use a trusted absolute Python 3 directory on PATH
outside the working directory and WindowsApps. The isolated parser receives
input by pipe with a 15 second maximum within the login deadline.

## Explicit signed exception for encrypted full-page export

Only with explicit authorization for the selected page and Dell recipient,
a signed job may transfer ciphertext using this exception. Keep plaintext,
private keys and credentials out of queue files, arguments and logs. The
operator must verify the signed request and result. The scripts do not
authenticate the transport. A digest alone cannot authenticate the sender.

1. On Dell prepare a single-use RSA key (2048 bits minimum) in a private
   ACL-protected directory. Keep the unencrypted private PEM on Dell. Bind
   its base64 DER SPKI public key, grant position (1 through 3), expected ID and fresh
   output path to the signed Lenovo request.
2. Run `node scripts/wiki-full.mjs PAGE SPKI_BASE64 OUTPUT EXPECTED_PAGE_ID`.
   The selected grant entry must match the signed ID before any page read. Only the
   lowercase SHA256 digest goes to stdout on success. Transfer the exclusive
   binary file, comprising the RSA-OAEP SHA256 wrapped AES-256 key, 12-byte
   nonce, GCM ciphertext of the complete page JSON and 16-byte tag.
3. On Dell with Python and cryptography installed run
   `python scripts/wiki_full.py INPUT SHA256 EXPECTED_PAGE_ID PRIVATE_PEM OUTPUT`.
   Use the verified signed digest and independently known numeric page ID.
   Choose a new file under private ACLs. The receiver writes untrusted UTF-8
   title and body text with list markers and tab-separated cells. It does
   no keyword filtering or truncation. Markup, attributes and exact layout
   are not preserved. Malformed markup can affect text extraction.
   Treat nonzero exits as failures and discard partial output.
