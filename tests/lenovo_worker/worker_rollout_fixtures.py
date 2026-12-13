"""Disposable Git and Shell Link I/O fixtures for worker rollout tests."""
import json
from pathlib import Path
import subprocess

import desktop_worker as dw


def fake_links(action, **data):
    path = Path(data.pop("path"))
    if action == "save":
        path.write_text(json.dumps(data), encoding="utf-8")
        return data
    if action == "read":
        return json.loads(path.read_text(encoding="utf-8"))
    raise AssertionError(action)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True,
                                   stderr=subprocess.PIPE).strip()


def checkout(root, origin):
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", origin)
    worker = root / "scripts" / "lenovo_worker"
    worker.mkdir(parents=True)
    for name in (*dw.ENTRIES.values(), "Launch-Worker.bat"):
        (worker / name).write_text("@echo off\n", encoding="utf-8")
    return root
