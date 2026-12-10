# Dell Node, worktree cache, and Playwright port guard

> Agent entry. Use this setup on the Dell Windows host to get deterministic
> per-repo Node versions in non-interactive shells, fast offline/online
> `node_modules` junction attachment for git/T3 worktrees, and a fail-closed
> origin check before Playwright runs on port `8098`.

## 1. Parallel Node isolation via `mise`

- User-space install (no Admin/UAC): `mise.exe` and `mise-shim.exe` live in
  `%USERPROFILE%\.local\bin`, with `.exe` shims in `%LOCALAPPDATA%\mise\shims`.
- User `PATH` places `%LOCALAPPDATA%\mise\shims` and `%USERPROFILE%\.local\bin`
  before `C:\nvm4w\nodejs` so non-interactive `powershell.exe -NoProfile` and
  `cmd.exe` shells resolve `node.exe` and `npm.exe` to `mise` shims.
- Key settings (`%USERPROFILE%\.config\mise\config.toml`):
  - `windows_shim_mode = "exe"` (no profile activation needed)
  - `idiomatic_version_file_enable_tools = ["node"]` (honors `.node-version` and `.nvmrc`)
- Installed runtimes:
  - `node@20` (global default via `mise use -g node@20`) for
    `l-loans-ui-private-mirror` (`engines.node: "^20.11.1"`, `npm` `10.x`).
  - `node@24` installed in parallel for repos with `.node-version` = `24`
    (such as `website-change-monitor`).
- Refresh shims after adding global packages: `mise reshim --force`.

## 2. Permanent `node_modules` cache & worktree attach

Cache root: `%USERPROFILE%\.cache\l-loans-ui-deps`

```text
.cache\l-loans-ui-deps\
├── manifest.json
├── by-lock\<LOCKFILE_SHA256>\
│   ├── manifest.json
│   └── node_modules\
└── profiles\
    └── feat-offline\
        └── node_modules\
```

`scripts/dell_env/setup-worktree-deps.ps1` attaches `node_modules` in a
worktree via NTFS directory junction (`mklink /J`, no Admin required):

1. If `<worktree>\node_modules` already exists (junction or directory), prints
   its target/status and exits `0` without modifying it.
2. Checks `by-lock\<sha256>\node_modules`; if found, attaches junction and exits `0`.
3. Unless `-NoOnlineInstall` is set, reads `registry=` from `.npmrc` and runs a
   short HEAD probe (`-RegistryTimeoutSec`, default `3`). When reachable, runs
   `npm ci` into a staging directory, promotes to `by-lock\<sha256>`, writes
   `manifest.json`, and attaches the junction.
4. When offline or registry unreachable, reads `%USERPROFILE%\.cache\l-loans-ui-deps\manifest.json`:
   - Matches `lockfileSha256` against cached profiles (for example
     `feat-offline`, `snapshotKind: "offline-compat"` where
     `@sme-foundation/core` is `38.39.1` with `@statist/*` and
     `@tinkoff/statist-web-client` present rather than `40.59.0` from
     Artifactory).
   - Otherwise falls back to `feat-offline` and prints a prominent SHA-mismatch
     warning.

> **Never run `npm install` on top of a shared junction.** Installing directly
> through the junction mutates the shared cache directory for every worktree
> pointing to that profile.

T3 project `l-loans-ui-private-mirror` registers this script with
`runOnWorktreeCreate: true`.

## 3. Playwright port `8098` origin guard

`apps/l-loans-ui-integrations/playwright.config.ts` sets
`reuseExistingServer: true` on `http://localhost:8098`. If another worktree or
`Temp` folder already owns port `8098`, Playwright silently tests the wrong
server.

Run before Playwright:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\dell_env\check-playwright-port.ps1 -WorktreePath <worktree>
```

- Exits `0` when port `8098` is free or all listening PIDs belong to
  `<worktree>` (normalized, boundary-safe path check).
- Exits `2` when any listener belongs to another directory or cannot be
  verified, printing the PID, process name, and command line.
- Never kills processes automatically.

## Checked Playwright execution

For a selected test filter, use the existing selected-check entrypoint with its [Playwright descriptor](dell-playwright-check.md). The local CLI probe resolves Node before profile isolation, preserves the absolute browser cache, and checks the port before running; no installation or foreign process termination is performed.
