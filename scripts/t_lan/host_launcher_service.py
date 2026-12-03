"""Local service for preconfigured worker launch requests."""
from __future__ import annotations
import argparse
import contextlib
import io
import json
import os
import time
from pathlib import Path
from typing import Any
from ._foundation import worker_launch
from .models import EXIT_INVALID, validate_target_name

LAUNCH_TRIGGER_SCHEMA = "t-lan/launch-trigger/1"

def _serve_launcher(args: argparse.Namespace) -> int:
    trigger_dir = Path(args.trigger_dir)
    trigger_dir.mkdir(parents=True, exist_ok=True)
    allow_path = Path(args.allowlist_file)
    allow_raw = json.loads(allow_path.read_text(encoding="utf-8-sig"))
    if not isinstance(allow_raw, dict):
        raise ValueError("allowlist-file must be a JSON object mapping target -> worker_config path")
    allowlist: dict[str, str] = {validate_target_name(k): str(Path(str(v)).resolve()) for k, v in allow_raw.items()}

    stop_path = Path(args.stop_file) if args.stop_file else None
    handled = 0
    while True:
        if stop_path and stop_path.exists():
            return 0
        for trig in sorted(trigger_dir.glob("*.trigger.json")):
            req_id = trig.name[: -len(".trigger.json")]
            done_tmp = trigger_dir / f".{req_id}.done.tmp"
            done_path = trigger_dir / f"{req_id}.done.json"
            result_obj: dict[str, Any]
            try:
                payload = json.loads(trig.read_text(encoding="utf-8"))
                with contextlib.suppress(OSError):
                    trig.unlink()
                if not isinstance(payload, dict) or payload.get("schema") != LAUNCH_TRIGGER_SCHEMA:
                    raise ValueError("invalid trigger schema")
                t_name = validate_target_name(str(payload.get("target") or ""))
                if payload.get("request_id") != req_id:
                    raise ValueError("request id mismatch")
                if t_name not in allowlist:
                    raise ValueError(f"target {t_name!r} not in static allowlist")
                wcfg = allowlist[t_name]
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = worker_launch.main(["--config", wcfg])
                raw_out = out_buf.getvalue().strip()
                launch_receipt = json.loads(raw_out) if raw_out else {}
                result_obj = {
                    "ok": rc == 0 and isinstance(launch_receipt, dict) and launch_receipt.get("outcome") == "ready",
                    "exit_code": rc,
                    "target": t_name,
                    "request_id": req_id,
                    "launcher_pid": os.getpid(),
                    "launch_receipt": launch_receipt,
                }
            except Exception as exc:  # noqa: BLE001
                with contextlib.suppress(OSError):
                    trig.unlink()
                result_obj = {"ok": False, "exit_code": EXIT_INVALID, "error": str(exc)}
            done_tmp.write_text(json.dumps(result_obj), encoding="utf-8")
            os.replace(done_tmp, done_path)
            handled += 1
            if args.max_requests and handled >= int(args.max_requests):
                return 0
        time.sleep(float(args.poll))
