"""Read-only Queue-Status projection and terminal refresh (stdlib only)."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SCHEMA = "lenovo-queue-set-status/1"
_LABELS = ("primary", "secondary")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_OUTCOMES = {"success", "worker_failure", "worker_timeout", "truncated", "unknown_status"}


def checkout_revision(checkout: Path):
    """Observe the viewer's own checkout, not a deployed-worker assertion."""
    try:
        checkout = checkout.resolve(strict=True)
        p = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--show-toplevel", "HEAD"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=3, check=False)
        lines = p.stdout.splitlines()
        if (p.returncode == 0 and len(lines) == 2
                and Path(lines[0]).resolve() == checkout and _SHA.fullmatch(lines[1])):
            return lines[1]
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def combined(snapshots, configs, revision):
    """Represent both snapshots; a shared cleaner belongs to the primary."""
    queues = dict(snapshots)
    if ("secondary" in queues
            and configs["primary"]["sharedDir"] == configs["secondary"]["sharedDir"]):
        secondary = queues["secondary"]
        if secondary["cleaner"]["state"] == "stopped":
            cleaner = {**queues["primary"]["cleaner"], "sharedFrom": "primary"}
        else:
            cleaner = {"role": "cleaner", "state": "unknown",
                       "detail": "secondary cleaner ownership conflicts or is unverified"}
        queues["secondary"] = {**secondary, "cleaner": cleaner}
    return {"schema": SCHEMA, "revision": revision, "queues": queues}


def _outcome(entry):
    value = entry.get("outcome")
    return value if value in _OUTCOMES else "unknown_status"


def _status(category, entry):
    if category == "active":
        if entry.get("ownerAlive") is not True:
            return "Claimed / owner unconfirmed"
        return ("Claimed / start confirmed" if entry.get("startConfirmed") is True
                else "Claimed / start unconfirmed")
    if category == "released":
        return "Released / " + _outcome(entry)
    if category == "releaseIssues":
        return "Finished / " + _outcome(entry) + " / release unverified"
    if category == "recentUnreleased":
        return "Finished / " + _outcome(entry)
    if category == "refused":
        return "Refused / unverified"
    return "Pending / unknown"


def rows(queues, recent):
    """All unresolved/released rows and one global limit on other results."""
    permanent, finished = [], []
    for label in _LABELS:
        if label not in queues:
            continue
        snapshot = queues[label]
        for category in ("active", "pending", "refused", "released",
                         "releaseIssues", "recentUnreleased"):
            for entry in snapshot.get(category, []):
                stamp = (entry["release"] if category in ("released", "releaseIssues")
                         else entry)
                item = (label, entry["id"], _status(category, entry),
                        stamp.get("timestamp"), stamp.get("timestampSource"))
                (finished if category == "recentUnreleased" else permanent).append(item)
    finished.sort(key=lambda row: (row[3] or "", row[0], row[1]), reverse=True)
    return permanent + finished[:max(0, recent)]


def render_table(queues, revision, recent=10, interval=None):
    """Only trusted labels/IDs/states and normalized timestamps enter text."""
    from queue_evidence import iso_utc

    head = revision if isinstance(revision, str) and _SHA.fullmatch(revision) else "unknown"
    lines = ["Queue-Status | Checkout HEAD: " + head]
    if interval is not None:
        lines.append(f"Refresh: {interval:g}s | Ctrl+C to stop | UTC")
    else:
        lines.append("UTC | read-only")
    for label in _LABELS:
        if label not in queues:
            continue
        snap = queues[label]
        def health(role):
            info = snap[role]
            state = info.get("state")
            state = state if state in ("up", "stopped", "unknown") else "unknown"
            return state + (" (shared primary)" if info.get("sharedFrom") == "primary" else "")
        connection = "ok" if snap["connection"].get("state") == "ok" else "lost"
        lines.append(f"{label}: worker {health('worker')} | cleaner {health('cleaner')} | queue {connection}")
    data = [("Queue", "Task ID", "Status", "Timestamp")]
    for label, job_id, status, value, source in rows(queues, recent):
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
            continue
        stamp = iso_utc(value)
        shown = (stamp[:19].replace("T", " ") + "Z" if stamp else "unknown")
        if stamp and source == "mtime":
            shown += " (mtime)"
        data.append((label, job_id, status, shown))
    widths = [max(len(row[i]) for row in data) for i in range(4)]
    def line(row):
        return " | ".join(value.ljust(widths[i]) if i < 3 else value
                          for i, value in enumerate(row))
    lines += ["", line(data[0]), "-+-".join("-" * w for w in widths)]
    lines.extend(line(row) for row in data[1:])
    if len(data) == 1:
        lines.append("No observed jobs.")
    lines.append("Claims prove ownership, not execution liveness. No queue changes.")
    return "\n".join(lines) + "\n"


@contextmanager
def terminal_mode(stream):
    """Enable Windows VT only for a real console; restore its prior mode."""
    if not stream.isatty():
        yield False
        return
    if os.name != "nt":
        yield os.environ.get("TERM") != "dumb"
        return
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetConsoleMode.argtypes = [w.HANDLE, c.POINTER(w.DWORD)]
    kernel.GetConsoleMode.restype = w.BOOL
    kernel.SetConsoleMode.argtypes = [w.HANDLE, w.DWORD]
    kernel.SetConsoleMode.restype = w.BOOL
    mode = w.DWORD()
    try:
        handle = msvcrt.get_osfhandle(stream.fileno())
        enabled = bool(kernel.GetConsoleMode(handle, c.byref(mode))
                       and kernel.SetConsoleMode(handle, mode.value | 0x0004))
    except (OSError, ValueError):
        enabled = False
    try:
        yield enabled
    finally:
        if enabled:
            kernel.SetConsoleMode(handle, mode.value)


def watch(frame, interval, stream=None, sleeper=None):
    """Refresh one alternate screen, never append frames to scrollback.

    Non-interactive output or a console without VT gets one plain snapshot.
    The caller reports that continuous refresh was unavailable.
    """
    stream = sys.stdout if stream is None else stream
    sleeper = time.sleep if sleeper is None else sleeper
    with terminal_mode(stream) as enabled:
        if not enabled:
            stream.write(frame())
            stream.flush()
            return False
        try:
            stream.write("\x1b[?1049h\x1b[?25l")
            while True:
                stream.write("\x1b[H\x1b[2J" + frame())
                stream.flush()
                sleeper(interval)
        finally:
            stream.write("\x1b[?25h\x1b[?1049l")
            stream.flush()
