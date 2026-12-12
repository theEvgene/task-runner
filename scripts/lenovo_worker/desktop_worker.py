"""Install the three checkout-bound Desktop/Worker shortcuts (no live jobs)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from operator_config import Refused, absolute, need
from launch_lock import plain_path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LINKS_PS = HERE / "desktop-links.ps1"
ENTRIES = {"1 - Start Worker.lnk": "Start-Worker.bat",
           "2 - Stop Worker.lnk": "Stop-Worker.bat",
           "3 - Queue Status.lnk": "Queue-Status.bat"}
LEGACY = {name.casefold() for name in (*ENTRIES.values(), "Launch-Worker.bat",
          "Show-Queue.bat", "launch.py", "worker_operator.py", "queue_screen.py")}


def git(root, *args):
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
    need(p.returncode == 0, "shortcut-checkout-unverified")
    return p.stdout.strip()


def native(action, **data):
    need(os.name == "nt", "windows-shortcuts-required")
    run = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                          str(LINKS_PS), "-Action", action], input=json.dumps(data),
                         capture_output=True, text=True, encoding="utf-8", timeout=20)
    need(run.returncode == 0, "shortcut-com-unavailable")
    return json.loads(run.stdout)


def wrapper_script(link):
    """Accept only known interpreters and a literal script invocation, not substrings."""
    target, args = Path(link["target"]), link["arguments"].strip()
    if target.name.casefold() in LEGACY:
        return target
    try:
        cmd = Path(os.environ.get("SystemRoot", "")) / "System32" / "cmd.exe"
        if target.is_absolute() and cmd.is_absolute() and target.samefile(cmd):
            match = re.fullmatch(r'(?i)(?:/d\s+)?/[ck]\s+(?:""([^"]+)""|"([^"]+)"|([^\s"]+))', args)
            if match:
                value = next(x for x in match.groups() if x is not None)
                if not re.search(r'[&|<>^%!\r\n]', value):
                    return Path(value)
        if target.is_absolute() and target.samefile(sys.executable):
            match = re.fullmatch(r'(?i)(?:"([^"]+\.py)"|([^\s"]+\.py))(?:\s+--config\s+(?:"[^"]+"|[^\s"]+))?', args)
            if match:
                return Path(next(x for x in match.groups() if x is not None))
    except (OSError, ValueError):
        pass
    return None


def owned(link, checkout):
    script = wrapper_script(link)
    if script is None or not script.is_absolute() or script.name.casefold() not in LEGACY:
        return False
    try:
        script = script.resolve()
        if [p.casefold() for p in (script.parent.parent.name, script.parent.name)] != ["scripts", "lenovo_worker"]:
            return False
        root = script.parents[2]
        if root == checkout:
            return True
        # An alternative checkout must independently identify the same origin.
        # Missing/unverifiable old paths are deliberately preserved.
        return (Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root
                and bool(git(checkout, "remote", "get-url", "origin"))
                and git(root, "remote", "get-url", "origin") == git(checkout, "remote", "get-url", "origin"))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False


def fingerprint(path):
    need(plain_path(path, stat.S_ISREG) and path.stat().st_size <= 1024 * 1024,
         "shortcut-file-unverified")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def observe(path, io):
    before = fingerprint(path)
    link = io("read", path=str(path))
    need(isinstance(link, dict) and all(isinstance(link.get(k), str)
         for k in ("target", "arguments", "workingDirectory")), "shortcut-unreadable")
    need(fingerprint(path) == before, "shortcut-changed")
    return link, before


def matches(link, desired):
    return (Path(link["target"]) == Path(desired["target"])
            and link["arguments"] == desired["arguments"]
            and Path(link["workingDirectory"]) == Path(desired["workingDirectory"]))


def install(checkout, desktop, io, receipt):
    checkout = absolute(str(checkout), local=True)
    need(checkout.is_dir() and Path(git(checkout, "rev-parse", "--show-toplevel")).resolve() == checkout,
         "shortcut-checkout-unverified")
    # Check the directory before resolving it: never follow a Worker junction.
    desktop = Path(desktop)
    need(desktop.is_absolute() and plain_path(desktop, stat.S_ISDIR), "desktop-unverified")
    desktop = absolute(str(desktop), local=True)
    folder = desktop / "Worker"
    desired = {}
    for name, script in ENTRIES.items():
        target = checkout / "scripts" / "lenovo_worker" / script
        need(plain_path(target, stat.S_ISREG), "shortcut-target-unavailable")
        desired[name.casefold()] = (name, {"target": str(target), "arguments": "",
                                          "workingDirectory": str(checkout)})
    existing, deletes = {}, []
    try:
        folder.lstat()
    except FileNotFoundError:
        pass
    else:
        need(plain_path(folder, stat.S_ISDIR), "worker-folder-conflict")
        for path in folder.iterdir():
            need(path.suffix.casefold() == ".lnk", "worker-folder-conflict")
            link, digest = observe(path, io)
            need(owned(link, checkout), "worker-folder-conflict")
            key = path.name.casefold()
            if key in desired:
                need(key not in existing, "worker-folder-conflict")
                existing[key] = (path, link, digest)
            else:
                deletes.append((path, digest))
    for path in desktop.iterdir():
        if path.suffix.casefold() != ".lnk":
            continue
        try:
            link, digest = observe(path, io)
            if owned(link, checkout):
                deletes.append((path, digest))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Unreadable/foreign desktop links are never deleted.
            continue
    folder.mkdir(exist_ok=True)
    need(plain_path(folder, stat.S_ISDIR), "worker-folder-conflict")
    for key, (name, want) in desired.items():
        dest = folder / name
        old = existing.get(key)
        if old and old[0].name == name and matches(old[1], want):
            receipt["unchanged"].append(name)
            continue
        with tempfile.TemporaryDirectory(prefix=".worker-link-", dir=folder) as temp:
            staged = Path(temp) / name
            io("save", path=str(staged), **want)
            need(matches(observe(staged, io)[0], want), "shortcut-save-unverified")
            if old:
                need(fingerprint(old[0]) == old[2], "shortcut-changed")
                # On Windows this also corrects the case of the owned name.
                if old[0] != dest and dest.exists():
                    raise Refused("shortcut-name-conflict")
                os.replace(staged, old[0])
                if old[0].name != name:
                    old[0].rename(dest)
                receipt["updated"].append(name)
            else:
                # Never overwrite a foreign file that appeared after planning.
                if os.name == "nt":
                    staged.rename(dest)
                else:
                    os.link(staged, dest)
                receipt["created"].append(name)
    for path, digest in deletes:
        need(fingerprint(path) == digest, "shortcut-changed")
        path.unlink()
        receipt["deleted"].append(str(path.relative_to(desktop)))
    need({p.name for p in folder.iterdir()} == set(ENTRIES), "worker-folder-conflict")
    for name, want in desired.values():
        need(matches(observe(folder / name, io)[0], want), "shortcut-readback-mismatch")
    receipt["state"] = "verified"


def synchronize(checkout=ROOT, *, desktop=None, io=native):
    receipt = {"schema": "lenovo-worker-shortcuts/1", "state": "refused", "reason": None,
               "created": [], "updated": [], "deleted": [], "unchanged": []}
    try:
        desktop = Path(io("locate")["desktop"]) if desktop is None else desktop
        install(checkout, desktop, io, receipt)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        receipt["reason"] = str(error) if isinstance(error, Refused) else "shortcut-operation-unavailable"
        if any(receipt[k] for k in ("created", "updated", "deleted")):
            receipt["state"] = "partial"
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    receipt = synchronize()
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["state"] == "verified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
