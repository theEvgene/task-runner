"""Shared offline signed-queue and dual-target fixtures for t-lan tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_lan import TARGETS_CONFIG_SCHEMA  # noqa: E402
from t_lan._foundation import bridge, job_ownership, lenovo_worker  # noqa: E402
from t_lan.cli import main as cli_main  # noqa: E402


def init_queue_dirs(queue_dir: Path) -> None:
    for sub in ("jobs", "results", "claims", "starts", "releases", "reservations"):
        (queue_dir / sub).mkdir(parents=True, exist_ok=True)


def write_raw_key(path: Path) -> bytes:
    key = os.urandom(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(key)
    return key


_DEAD_PID_COUNTER = 4_194_004


def find_dead_pid() -> int:
    global _DEAD_PID_COUNTER
    from t_lan._foundation import worker_proc  # noqa: E402

    while True:
        cand = _DEAD_PID_COUNTER
        _DEAD_PID_COUNTER += 4
        if not worker_proc.is_alive(cand):
            return cand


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


def plant_retained_claim(
    queue_dir: Path,
    key: bytes,
    workdir: Path,
    *,
    owner_pid: int,
    child_pid: int | None = None,
    command: str = "Write-Output 'retained'",
) -> str:
    jid = bridge.generate_job_id()
    payload = bridge.build_job_payload(
        job_id=jid,
        command=command,
        working_directory=str(workdir),
        timeout_seconds=30,
        max_output_bytes=65536,
        expected_working_directory=str(workdir),
    )
    env = bridge.seal(payload, key)
    bridge.publish(str(queue_dir / "jobs"), jid, env)
    prepared = lenovo_worker._prepare_job(queue_dir, key, jid)
    resources = list(prepared.resources) if not isinstance(prepared, str) else []
    env_sha = hashlib.sha256(env).hexdigest()
    owner = {"instance": "fixture-lenovo", "pid": int(owner_pid)}
    gen = uuid.uuid4().hex
    claim = {
        "schema": job_ownership.CLAIM_SCHEMA,
        "kind": "claim",
        "id": jid,
        "owner": owner,
        "generation": gen,
        "claimed_at": "2026-01-01T00:00:00+00:00",
        "resources": resources,
        "job_envelope_sha256": env_sha,
        "state": "owned-unknown-until-signed-result",
    }
    (queue_dir / "claims" / f"{jid}.json").write_bytes(bridge.seal(claim, key))
    if child_pid is not None:
        start = {
            "schema": job_ownership.START_SCHEMA,
            "kind": "start",
            "id": jid,
            "owner": owner,
            "generation": gen,
            "child_pid": int(child_pid),
            "started_at": "2026-01-01T00:00:01+00:00",
            "resources": resources,
            "job_envelope_sha256": env_sha,
        }
        (queue_dir / "starts" / f"{jid}.json").write_bytes(bridge.seal(start, key))
    return jid


def make_dual_target_env(tmp_root: Path) -> dict[str, Any]:
    workdir = tmp_root / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_root / "t-lan-state"
    log_file = tmp_root / "logs" / "t-lan.jsonl"

    targets: dict[str, Any] = {}
    keys: dict[str, bytes] = {}
    key_files: dict[str, Path] = {}
    queues: dict[str, Path] = {}
    worker_state_dirs: list[Path] = []
    worker_configs: dict[str, Path] = {}

    for name in ("primary", "secondary"):
        qdir = tmp_root / f"queue-{name}"
        init_queue_dirs(qdir)
        queues[name] = qdir
        kpath = tmp_root / "keys" / f"{name}.key"
        key_files[name] = kpath
        keys[name] = write_raw_key(kpath)
        sdir = tmp_root / f"shared-{name}"
        tdir = tmp_root / f"trash-{name}"
        wdir = tmp_root / f"wstate-{name}"
        sdir.mkdir(parents=True, exist_ok=True)
        tdir.mkdir(parents=True, exist_ok=True)
        wdir.mkdir(parents=True, exist_ok=True)
        worker_state_dirs.append(wdir)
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
        wpath = tmp_root / f"{name}-worker.json"
        wpath.write_text(json.dumps(wcfg), encoding="utf-8")
        worker_configs[name] = wpath
        targets[name] = {
            "queue_dir": str(qdir),
            "key_file": str(kpath),
            "key_format": "raw",
            "lenovo_checkout": str(workdir),
            "lenovo_python": sys.executable,
            "worker_config": str(wpath),
            "worker_state_dir": str(wdir),
            "wait": 20.0,
            "poll": 0.12,
            "job_timeout": 30,
            "max_output": 65536,
        }

    cfg_path = tmp_root / "targets.json"
    cfg_path.write_text(
        json.dumps({"schema": TARGETS_CONFIG_SCHEMA, "default_target": "primary", "targets": targets}),
        encoding="utf-8",
    )
    return {
        "root": tmp_root,
        "workdir": workdir,
        "cfg_path": cfg_path,
        "state_dir": state_dir,
        "log_file": log_file,
        "queues": queues,
        "keys": keys,
        "key_files": key_files,
        "worker_configs": worker_configs,
        "worker_state_dirs": worker_state_dirs,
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


def run_worker_once(queue_dir: Path, key_path: Path, shared_dir: Path) -> subprocess.CompletedProcess[str]:
    worker_py = SCRIPTS_DIR / "lenovo_worker" / "worker.py"
    shared_dir.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(worker_py),
            "--queue",
            str(queue_dir),
            "--key-file",
            str(key_path),
            "--shared",
            str(shared_dir),
            "--once",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )


def start_worker_for_test(worker_cfg_path: Path) -> int:
    """Invoke lenovo_worker/launch.py on behalf of the Lenovo fixture side."""
    import contextlib
    from t_lan._foundation import worker_launch  # noqa: E402

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        return worker_launch.main(["--config", str(worker_cfg_path)])
