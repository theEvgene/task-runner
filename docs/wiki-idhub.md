# Managed Wiki reads on Lenovo

Use a clean Windows Node process on the approved Lenovo with the existing
T_JIRA_AUTH_CONFIG and managed worker. Follow t-jira-auth.md for private
ACLs and runtime restrictions. No diagnostic flags, TLS overrides, inherited
Jira credentials, browser cookies, bridge, scheduled retries or separate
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
