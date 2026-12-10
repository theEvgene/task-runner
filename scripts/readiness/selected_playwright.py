"""Dell-only Playwright adapter for the existing selected-check entrypoint."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
# Full repository paths also make these executable inputs visible to the selector.
PROBE = SCRIPTS.parent / "scripts/dell_env/worktree-cli.mjs"
PORT_GUARD = SCRIPTS.parent / "scripts/dell_env/check-playwright-port.ps1"
SCHEMA = "dell-playwright-check/1"
RECEIPT = "dell-playwright-receipt/1"


class NotStarted(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def require(ok, reason):
    if not ok:
        raise NotStarted(reason)


def absolute(value):
    require(isinstance(value, str) and Path(value).is_absolute(), "absolute-path-required")
    return Path(value).resolve()


def descriptor(raw):
    required = {"schema", "worktree", "config", "filter", "revision", "runDir", "browsers"}
    require(isinstance(raw, dict) and required <= set(raw)
            and not set(raw) - required - {"cache", "port", "timeoutSeconds"}
            and raw["schema"] == SCHEMA, "descriptor-invalid")
    worktree, config, run_dir = map(absolute, (raw["worktree"], raw["config"], raw["runDir"]))
    require(config.is_relative_to(worktree), "config-outside-worktree")
    require(not run_dir.is_relative_to(worktree) and not worktree.is_relative_to(run_dir), "run-dir-inside-worktree")
    require(isinstance(raw["revision"], str) and re.fullmatch(r"[0-9a-f]{40}", raw["revision"]), "revision-invalid")
    filters = raw["filter"]
    require(isinstance(filters, list) and 1 <= len(filters) <= 16
            and all(isinstance(item, str) and 0 < len(item) <= 1024 and not item.startswith("-")
                    and "\0" not in item and "\n" not in item and "\r" not in item for item in filters), "filter-invalid")
    browsers = raw["browsers"]
    require(isinstance(browsers, list) and 1 <= len(browsers) <= 3
            and all(isinstance(item, str) and item in ("chromium", "firefox", "webkit") for item in browsers)
            and len(set(browsers)) == len(browsers), "browsers-invalid")
    port, timeout = raw.get("port", 8098), raw.get("timeoutSeconds", 600)
    require(type(port) is int and 1 <= port <= 65535 and type(timeout) is int and 1 <= timeout <= 600, "bounds-invalid")
    return {**raw, "worktree": str(worktree), "config": str(config), "runDir": str(run_dir),
            "port": port, "timeoutSeconds": timeout}


def probe(argv, cwd, env, timeout=30):
    try:
        return subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise NotStarted("preflight-command-unavailable") from error


def guard(config, env):
    shell = shutil.which("powershell.exe")
    require(shell and PORT_GUARD.is_file(), "port-guard-unavailable")
    result = probe([shell, "-NoProfile", "-NonInteractive", "-File", str(PORT_GUARD),
                    "-WorktreePath", config["worktree"], "-Port", str(config["port"]), "-Json"],
                   config["worktree"], env)
    require(result.returncode == 0, "port-blocked" if result.returncode == 2 else "port-guard-unavailable")
    try:
        report = json.loads(result.stdout)
    except ValueError as error:
        raise NotStarted("port-guard-unverified") from error
    require(isinstance(report, dict) and report.get("status") in ("free", "owned")
            and report.get("port") == config["port"]
            and isinstance(report.get("worktreePath"), str)
            and Path(report["worktreePath"]).resolve() == Path(config["worktree"]), "port-guard-unverified")


def browser_cache(config, env):
    value = config.get("cache", env.get("PLAYWRIGHT_BROWSERS_PATH"))
    if value is None:
        local = env.get("LOCALAPPDATA")
        require(local and Path(local).is_absolute(), "browser-cache-unavailable")
        value = str(Path(local) / "ms-playwright")
    require(isinstance(value, str) and Path(value).is_absolute(), "browser-cache-unavailable")
    cache = Path(value).resolve()
    require(cache.is_dir(), "browser-cache-unavailable")
    return str(cache)


def selected_descriptor(config, argv):
    return {"check": {"name": "playwright", "host": "dell", "effect": "read-only", "argv": argv,
                      "cwd": config["worktree"], "expectedRevision": config["revision"],
                      "timeoutSeconds": config["timeoutSeconds"], "maxOutputBytes": 65536},
            "dell": {"revisionRepository": config["worktree"], "git": "git"}}


def test_argv(node, cli, config, run_dir):
    # Filters stay direct positionals after the known options: descriptor
    # validation already refuses a filter starting with '-', so no option
    # terminator is needed. Playwright 1.61 removes every argument after '--'
    # from its test filters (playwright/lib/program.js), so a separator there
    # silently ran the whole testDir.
    return [node, cli, "test", "--config", config["config"], "--reporter=line,json",
            "--output", str(run_dir / "results"), *config["filter"]]


def prepare(config, env, profile, preflight):
    worktree = config["worktree"]
    require(Path(config["config"]).is_file(), "config-missing")
    require(Path(worktree).is_dir(), "cwd-missing")
    # Resolve the actual Node executable while mise still sees the owner profile.
    node = shutil.which("node")
    require(node, "node-missing")
    resolved = probe([node, "-p", "process.execPath"], worktree, env)
    require(resolved.returncode == 0, "node-unavailable")
    node = str(absolute(resolved.stdout.strip()))
    require(Path(node).is_file(), "node-unavailable")
    status = preflight(selected_descriptor(config, [node]))
    require(status["state"] == "confirmed" and status["observed"] == config["revision"], status["reason"])
    root = probe(["git", "-C", worktree, "rev-parse", "--show-toplevel"], worktree, env)
    require(root.returncode == 0 and absolute(root.stdout.strip()) == Path(worktree), "worktree-unbound")
    cache = browser_cache(config, env)
    guard(config, env)
    isolated = {**env, "LOCALAPPDATA": str(profile), "PLAYWRIGHT_BROWSERS_PATH": cache,
                "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1"}
    result = probe([node, str(PROBE), "probe-playwright", *config["browsers"]], worktree, isolated, 45)
    try:
        found = json.loads(result.stdout)
    except ValueError as error:
        raise NotStarted("playwright-probe-unverified") from error
    reasons = {"cli-missing", "version-mismatch", "node-version-unsupported", "dependency-unavailable",
               "browser-cache-unavailable", "browser-unavailable", "browser-outside-cache", "browser-invalid"}
    if result.returncode != 0 or not isinstance(found, dict) or found.get("ok") is not True:
        reason = found.get("reason") if isinstance(found, dict) else None
        raise NotStarted(reason if reason in reasons else "playwright-probe-unverified")
    cli = str(absolute(found.get("cli")))
    require(Path(cli).is_file() and absolute(found.get("node")) == Path(node), "cli-unverified")
    version = probe([node, cli, "--version"], worktree, isolated)
    require(version.returncode == 0 and version.stdout.strip() == "Version " + str(found.get("version")), "version-mismatch")
    run_dir = Path(config["runDir"])
    argv = test_argv(node, cli, config, run_dir)
    isolated["PLAYWRIGHT_JSON_OUTPUT_FILE"] = str(run_dir / "report.json")
    # Both guards again immediately before the test child is spawned.
    status = preflight(selected_descriptor(config, argv))
    require(status["state"] == "confirmed" and status["observed"] == config["revision"], status["reason"])
    guard(config, env)
    return argv, isolated, cache, found["version"], status["observed"]


def counts(path):
    try:
        if path.stat().st_size > 32 * 1024 * 1024:
            return None
        stats = json.loads(path.read_text(encoding="utf-8"))["stats"]
        keys = ("expected", "unexpected", "flaky", "skipped")
        if all(type(stats.get(key)) is int and stats[key] >= 0 for key in keys):
            return {key: stats[key] for key in keys}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def write_receipt(path, receipt):
    # Atomic replacement only inside the exclusively claimed run directory.
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(tmp, path)


STOP_WAIT_SECONDS = 10


def stop_child(child):
    """Attempt to stop only the owned child; success requires a real exit."""
    stop = {"kill": "requested", "wait": "unconfirmed"}
    try:
        child.kill()
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        stop.update(kill="failed", killError=type(error).__name__)
    try:
        code = child.wait(timeout=STOP_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        stop["wait"] = "timeout"
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        stop.update(wait="failed", waitError=type(error).__name__)
    else:
        if type(code) is int:
            stop["wait"] = "confirmed"
            return {"terminationConfirmed": True, "exitCode": code, "stop": stop}
        stop["wait"] = "exit-unverified"
    return {"terminationConfirmed": False, "exitCode": None, "stop": stop}


def wait_child(child, timeout):
    try:
        code = child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        reason = "timeout"
    except KeyboardInterrupt:
        reason = "interrupted"
    except (OSError, subprocess.SubprocessError):
        reason = "wait-failed"
    else:
        if type(code) is int:
            return {"state": "passed" if code == 0 else "failed",
                    "reason": "completed" if code == 0 else "nonzero-exit",
                    "exitCode": code, "terminationConfirmed": True, "stop": None}
        reason = "exit-unverified"
    result = stop_child(child)
    confirmed = result["terminationConfirmed"]
    return {**result, "state": "failed" if confirmed else "unknown",
            "reason": reason if confirmed else reason + "-stop-unconfirmed"}


def run_playwright(raw, *, preflight, git_head, protected=()):
    # Only a newly claimed directory belongs to this invocation. In particular,
    # never inspect or overwrite a receipt left by an earlier invocation.
    try:
        config = descriptor(raw)
        run_dir = Path(config["runDir"])
        require(not any(run_dir.is_relative_to(Path(p).resolve()) or Path(p).resolve().is_relative_to(run_dir)
                        for p in protected if p), "run-dir-protected")
    except OSError as error:
        raise NotStarted("descriptor-path-unavailable") from error
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as error:
        raise NotStarted("run-directory-exists") from error
    except OSError as error:
        raise NotStarted("run-directory-unavailable") from error
    log_path, receipt_path = run_dir / "playwright.log", run_dir / "receipt.json"
    receipt = {"schema": RECEIPT, "state": "not-started", "reason": None, "command": None,
               "revision": {"expected": config["revision"], "observed": None}, "exitCode": None,
               "logPath": str(log_path), "receiptPath": str(receipt_path), "counts": None,
               "cachePath": None, "version": None, "childPid": None,
               "terminationConfirmed": None, "stop": None}
    try:
        log = log_path.open("xb")
    except OSError as error:
        raise NotStarted("run-log-unavailable") from error
    try:
        profile = Path(tempfile.mkdtemp(prefix="localappdata-", dir=run_dir))
    except OSError as error:
        try:
            log.close()
        except OSError:
            # No child was started; a close failure cannot make its exit unknown.
            pass
        raise NotStarted("run-profile-unavailable") from error
    try:
        with log:
            try:
                argv, env, cache, version, revision = prepare(config, dict(os.environ), profile, preflight)
                receipt.update(command=argv, cachePath=cache, version=version)
                receipt["revision"]["observed"] = revision
                try:
                    child = subprocess.Popen(argv, cwd=config["worktree"], env=env,
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                except OSError as error:
                    raise NotStarted("test-spawn-failed") from error
                receipt.update(state="running", reason="child-started", childPid=child.pid,
                               terminationConfirmed=False)
                try:
                    write_receipt(receipt_path, receipt)
                except BaseException:
                    # Do not abandon the owned child if the initial receipt write fails.
                    receipt.update(stop_child(child))
                    receipt.update(state="unknown", reason="running-receipt-write-failed")
                    write_receipt(receipt_path, receipt)
                    raise
                receipt.update(wait_child(child, config["timeoutSeconds"]))
                if receipt["terminationConfirmed"]:
                    observed = git_head("git", config["worktree"])
                    receipt["revision"]["observed"] = observed
                    if observed != config["revision"] and receipt["stop"] is None:
                        receipt.update(state="failed", reason="revision-changed")
                    receipt["counts"] = counts(run_dir / "report.json")
                else:
                    # The child may still use the isolated profile and write its report.
                    # Preserve both; do not treat a partial report as final evidence.
                    receipt["revision"]["observed"] = None
            except NotStarted as error:
                receipt["reason"] = error.reason
                log.write((error.reason + "\n").encode("utf-8"))
            finally:
                # Keep the profile when the direct child's termination is unproven.
                if receipt["terminationConfirmed"] is not False:
                    shutil.rmtree(profile, ignore_errors=True)
            write_receipt(receipt_path, receipt)
    except OSError as error:
        # Receipt/log I/O can also fail while recording a preflight refusal.
        # The state is changed to running immediately after Popen succeeds;
        # never turn an ambiguous post-spawn result into a not-started one.
        if receipt["state"] == "not-started":
            raise NotStarted("run-preflight-io-unavailable") from error
        raise
    code = receipt["exitCode"]
    if receipt["state"] == "unknown":
        return receipt, 3
    if receipt["reason"] == "interrupted":
        return receipt, 130
    return receipt, (0 if receipt["state"] == "passed" else code if type(code) is int and 1 <= code <= 255 else 1)
