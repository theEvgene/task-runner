"""Shared offline signed-queue fixtures for t-lan Mechanic 1 tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
LENOVO_WORKER_DIR = SCRIPTS_DIR / "lenovo_worker"
for _path in (SCRIPTS_DIR, LENOVO_WORKER_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from t_lan import BRIDGE_CONFIG_SCHEMA, TARGETS_CONFIG_SCHEMA  # noqa: E402
from t_lan.cli import main as cli_main  # noqa: E402


def init_queue_dirs(queue_dir: Path) -> None:
    for sub in ("jobs", "results", "claims", "starts", "releases", "reservations"):
        (queue_dir / sub).mkdir(parents=True, exist_ok=True)


def write_raw_key(path: Path) -> bytes:
    key = os.urandom(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key)
    return key


def stop_worker_pids(state_dirs: list[Path]) -> None:
    for sdir in state_dirs:
        if not sdir.is_dir():
            continue
        for role in ("worker", "cleaner"):
            pfile = sdir / f"{role}.pid"
            if not pfile.is_file():
                continue
            try:
                rec = json.loads(pfile.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                continue
            pid = rec.get("pid") if isinstance(rec, dict) else None
            if isinstance(pid, int) and pid > 0 and pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )


def make_single_queue_env(tmp_root: Path, *, target_name: str = "default", use_targets_schema: bool = False) -> dict[str, Any]:
    workdir = tmp_root / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_root / "t-lan-state"
    log_file = tmp_root / "logs" / "t-lan.jsonl"

    qdir = tmp_root / f"queue-{target_name}"
    init_queue_dirs(qdir)
    kpath = tmp_root / "keys" / f"{target_name}.key"
    key = write_raw_key(kpath)
    sdir = tmp_root / f"shared-{target_name}"
    tdir = tmp_root / f"trash-{target_name}"
    wdir = tmp_root / f"wstate-{target_name}"
    sdir.mkdir(parents=True, exist_ok=True)
    tdir.mkdir(parents=True, exist_ok=True)
    wdir.mkdir(parents=True, exist_ok=True)

    wcfg = {
        "queueDir": str(qdir),
        "sharedDir": str(sdir),
        "keyFile": str(kpath),
        "keyFormat": "raw",
        "trashDir": str(tdir),
        "stateDir": str(wdir),
        "workerCwd": str(workdir),
        "python": sys.executable,
        "workerPoll": 0.15,
        "cleanerInterval": 300,
        "smb": {"fixtureLocalDir": str(sdir)},
    }
    wpath = tmp_root / f"{target_name}-worker.json"
    wpath.write_text(json.dumps(wcfg), encoding="utf-8")

    cfg_path = tmp_root / "lan-bridge.json"
    entry = {
        "queue_dir": str(qdir),
        "key_file": str(kpath),
        "key_format": "raw",
        "lenovo_checkout": str(workdir),
        "wait_seconds": 20.0,
        "poll_seconds": 0.12,
        "job_timeout_seconds": 30,
        "max_output_bytes": 65536,
    }
    if use_targets_schema:
        cfg_obj = {"schema": TARGETS_CONFIG_SCHEMA, "default_target": target_name, "targets": {target_name: entry}}
    else:
        cfg_obj = {"schema": BRIDGE_CONFIG_SCHEMA, "target": target_name, **entry}
    cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")

    return {
        "root": tmp_root,
        "target": target_name,
        "workdir": workdir,
        "cfg_path": cfg_path,
        "state_dir": state_dir,
        "log_file": log_file,
        "queue": qdir,
        "key": key,
        "key_file": kpath,
        "shared_dir": sdir,
        "worker_config": wpath,
        "worker_state_dirs": [wdir],
    }


def call_cli(argv: list[str], env: dict[str, Any] | None = None, *, with_common: bool = True) -> tuple[int, Any, str]:
    full = list(argv)
    if with_common and env is not None:
        full.extend(["--config", str(env["cfg_path"]), "--state-dir", str(env["state_dir"]), "--log-file", str(env["log_file"])])
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(full)
    raw = buf.getvalue()
    try:
        return rc, json.loads(raw), raw
    except json.JSONDecodeError:
        return rc, raw, raw


def start_worker_for_test(worker_cfg_path: Path) -> int:
    import launch as worker_launch  # noqa: E402

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        return worker_launch.main(["--config", str(worker_cfg_path)])
