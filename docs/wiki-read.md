# Read a Wiki page on Lenovo

Use Python 3 on Lenovo with an approved Confluence personal access token for
`wiki.tcsbank.ru` supplied locally as process environment variable `T_WIKI_TOKEN`.
Keep it out of command arguments, queue payloads and logs. No Jira session is used.

```powershell
python scripts/wiki_read.py 123456
```

Pass the numeric page ID only. The command sends one HTTPS GET, refuses redirects
and prints JSON with `id`, `title` and `storage` (untrusted Confluence storage markup).
Treat output as internal page content. Exit 1 indicates a configuration, access,
transport or response error. For 401 or 403 check the Wiki token and page permissions.
