"""Offline fixture setup/teardown and baseline helpers for t-lan standalone evals."""

from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from ._foundation import bridge, job_ownership, lenovo_worker
from .models import EXIT_INVALID, TLanError


def load_baseline_pass_rate(baseline_path: str) -> float:
    bfile = Path(baseline_path)
    if not bfile.is_file():
        raise TLanError("eval_baseline_missing", f"Eval baseline file not found: {baseline_path}", exit_code=EXIT_INVALID)
    try:
        raw = bfile.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise TLanError("eval_baseline_malformed", f"Cannot read eval baseline: {exc}", exit_code=EXIT_INVALID) from exc
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        raise TLanError("eval_baseline_malformed", f"Eval baseline is empty: {baseline_path}", exit_code=EXIT_INVALID)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        try:
            obj = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise TLanError("eval_baseline_malformed", f"Malformed eval baseline JSON/JSONL: {exc}", exit_code=EXIT_INVALID) from exc
    if not isinstance(obj, dict):
        raise TLanError("eval_baseline_malformed", "Eval baseline entry must be a JSON object", exit_code=EXIT_INVALID)
    metrics = obj.get("metrics")
    if isinstance(metrics, dict) and "pass_rate" in metrics:
        rate_raw = metrics["pass_rate"]
    elif "pass_rate" in obj:
        rate_raw = obj["pass_rate"]
    else:
        raise TLanError("eval_baseline_malformed", "Eval baseline missing metrics.pass_rate or pass_rate", exit_code=EXIT_INVALID)
    if type(rate_raw) is bool or not isinstance(rate_raw, (int, float)) or not math.isfinite(float(rate_raw)) or not (0.0 <= float(rate_raw) <= 1.0):
        raise TLanError("eval_baseline_malformed", f"Invalid baseline pass_rate: {rate_raw!r}", exit_code=EXIT_INVALID)
    return float(rate_raw)


def init_queue_dirs(queue_dir: Path) -> None:
    for sub in ("jobs", "results", "claims", "starts", "releases", "reservations"):
        (queue_dir / sub).mkdir(parents=True, exist_ok=True)


def write_key(path: Path) -> bytes:
    raw = os.urandom(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return raw


def make_worker_cfg(
    root: Path,
    name: str,
    *,
    queue_dir: Path,
    shared_dir: Path,
    key_file: Path,
    trash_dir: Path,
    state_dir: Path,
    cwd: Path,
) -> Path:
    shared_dir.mkdir(parents=True, exist_ok=True)
    trash_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    wcfg = {
        "queueDir": str(queue_dir),
        "sharedDir": str(shared_dir),
        "keyFile": str(key_file),
        "keyFormat": "raw",
        "trashDir": str(trash_dir),
        "stateDir": str(state_dir),
        "workerCwd": str(cwd),
        "python": sys.executable,
        "workerPoll": 0.2,
        "cleanerInterval": 300,
        "smb": {"fixtureLocalDir": str(shared_dir)},
    }
    wpath = root / f"{name}-worker.json"
    wpath.write_text(json.dumps(wcfg), encoding="utf-8")
    return wpath


def stop_pids_in_state_dirs(state_dirs: list[Path]) -> None:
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
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


_DEAD_PID_COUNTER = 4_195_004


def find_dead_pid() -> int:
    global _DEAD_PID_COUNTER
    from ._foundation import worker_proc

    while True:
        cand = _DEAD_PID_COUNTER
        _DEAD_PID_COUNTER += 4
        if not worker_proc.is_alive(cand):
            return cand


def plant_claim(queue_dir: Path, key: bytes, workdir: Path, *, owner_pid: int, child_pid: int | None = None, cmd: str = "Write-Output 'stuck'") -> str:
    jid = bridge.generate_job_id()
    payload = bridge.build_job_payload(
        job_id=jid,
        command=cmd,
        working_directory=str(workdir),
        timeout_seconds=30,
        max_output_bytes=65536,
        expected_working_directory=str(workdir),
    )
    env = bridge.seal(payload, key)
    bridge.publish(str(queue_dir / "jobs"), jid, env)
    prep = lenovo_worker._prepare_job(queue_dir, key, jid)
    res = list(prep.resources) if not isinstance(prep, str) else []
    sha = hashlib.sha256(env).hexdigest()
    owner = {"instance": "eval-lenovo", "pid": int(owner_pid)}
    gen = uuid.uuid4().hex
    claim = {
        "schema": job_ownership.CLAIM_SCHEMA,
        "kind": "claim",
        "id": jid,
        "owner": owner,
        "generation": gen,
        "claimed_at": "2026-01-01T00:00:00+00:00",
        "resources": res,
        "job_envelope_sha256": sha,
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
            "resources": res,
            "job_envelope_sha256": sha,
        }
        (queue_dir / "starts" / f"{jid}.json").write_bytes(bridge.seal(start, key))
    return jid
