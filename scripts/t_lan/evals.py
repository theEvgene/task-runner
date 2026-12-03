"""Standalone on-demand offline fixture agent evals for t-lan Mechanic 1."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import BRIDGE_CONFIG_SCHEMA, EVAL_SCHEMA_VERSION
from ._eval_fixtures import (
    init_queue_dirs,
    load_baseline_pass_rate,
    make_worker_cfg,
    start_fixture_worker,
    stop_pids_in_state_dirs,
    write_key,
)
from .spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD
from .state import StateStore, compute_request_digest


def finalize_eval_report(
    scenarios: list[dict[str, Any]],
    call_counters: dict[str, int],
    *,
    baseline_path: str | None = None,
    metrics_out: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Compute aggregate eval metrics, compare against baseline, and optionally persist JSONL."""
    passed_count = sum(1 for s in scenarios if s["passed"])
    total = len(scenarios)
    pass_rate = round(passed_count / total, 4) if total else 0.0
    recovery_scenarios = [s for s in scenarios if s.get("error_recovery")]
    recovery_passed = sum(1 for s in recovery_scenarios if s["passed"])
    baseline_comparison: dict[str, Any] | None = None
    regressed = False

    if baseline_path:
        base_rate = load_baseline_pass_rate(baseline_path)
        regressed = pass_rate < base_rate
        baseline_comparison = {
            "baseline_pass_rate": base_rate,
            "current_pass_rate": pass_rate,
            "delta": round(pass_rate - base_rate, 4),
            "regressed": regressed,
        }

    report = {
        "schema": EVAL_SCHEMA_VERSION,
        "ok": passed_count == total and not regressed,
        "command": "eval",
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "metrics": {
            "scenarios_total": total,
            "scenarios_passed": passed_count,
            "pass_rate": pass_rate,
            "regressed": regressed,
            "cli_calls_total": call_counters["total"],
            "cli_calls_ok": call_counters["ok"],
            "cli_calls_error": call_counters["error"],
            "expected_calls_total": call_counters["expected"],
            "extra_actions_total": max(0, call_counters["total"] - call_counters["expected"]),
            "error_recovery_scenarios": len(recovery_scenarios),
            "error_recovery_passed": recovery_passed,
        },
        "baseline_comparison": baseline_comparison,
        "scenarios": scenarios,
    }
    if metrics_out:
        mpath = Path(metrics_out)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        with mpath.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False, separators=(",", ":")) + "\n")

    return report, (0 if report["ok"] else 1)


def run_evals(
    *,
    baseline_path: str | None = None,
    metrics_out: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Run all standalone offline fixture agent evals for Mechanic 1."""
    from .cli import main as cli_main

    if baseline_path:
        load_baseline_pass_rate(baseline_path)

    scenarios: list[dict[str, Any]] = []
    call_counters = {"total": 0, "ok": 0, "error": 0, "expected": 0}
    worker_state_dirs: list[Path] = []

    with tempfile.TemporaryDirectory(prefix="t-lan-eval-", ignore_cleanup_errors=True) as tmp_str:
        tmp = Path(tmp_str)
        workdir = tmp / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        state_dir = tmp / "t-lan-state"
        log_file = tmp / "logs" / "eval.jsonl"

        qdir = tmp / "queue-default"
        init_queue_dirs(qdir)
        kpath = tmp / "keys" / "default.key"
        write_key(kpath)
        w_state = tmp / "wstate-default"
        worker_state_dirs.append(w_state)
        wcfg_path = make_worker_cfg(
            tmp,
            "default",
            queue_dir=qdir,
            shared_dir=tmp / "shared-default",
            key_file=kpath,
            trash_dir=tmp / "trash-default",
            state_dir=w_state,
            cwd=workdir,
        )

        cfg_path = tmp / "lan-bridge.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "schema": BRIDGE_CONFIG_SCHEMA,
                    "target": "default",
                    "queue_dir": str(qdir),
                    "key_file": str(kpath),
                    "key_format": "raw",
                    "lenovo_checkout": str(workdir),
                    "wait_seconds": 10.0,
                    "poll_seconds": 0.1,
                    "job_timeout_seconds": 30,
                    "max_output_bytes": 65536,
                }
            ),
            encoding="utf-8",
        )

        common = ["--config", str(cfg_path), "--state-dir", str(state_dir), "--log-file", str(log_file)]
        scen_calls = {"n": 0, "err": 0, "bytes": 0}

        def call(argv: list[str], *, include_common: bool = True) -> tuple[int, Any]:
            full_argv = [*argv, *common] if include_common else [*argv, "--log-file", str(log_file)]
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(full_argv)
            scen_calls["n"] += 1
            call_counters["total"] += 1
            if code == 0:
                call_counters["ok"] += 1
            else:
                scen_calls["err"] += 1
                call_counters["error"] += 1
            raw = buf.getvalue()
            scen_calls["bytes"] += len(raw.encode("utf-8"))
            try:
                return code, json.loads(raw)
            except json.JSONDecodeError:
                return code, raw

        def record(name: str, passed: bool, *, expected_calls: int, error_recovery: bool = False) -> None:
            call_counters["expected"] += expected_calls
            extra = max(0, scen_calls["n"] - expected_calls)
            scenarios.append(
                {
                    "name": name,
                    "passed": bool(passed),
                    "cli_calls": scen_calls["n"],
                    "cli_errors": scen_calls["err"],
                    "response_bytes": scen_calls["bytes"],
                    "expected_calls": expected_calls,
                    "extra_actions": extra,
                    "error_recovery": error_recovery,
                }
            )
            scen_calls["n"] = 0
            scen_calls["err"] = 0
            scen_calls["bytes"] = 0

        try:
            launch_rc = start_fixture_worker(wcfg_path)

            # 1. Help, zero side effects (no log writes), <= 20 commands, log_file discovery
            c_hj, hj = call(["--help", "--json", "--log-file", str(log_file)], include_common=False)
            record(
                "help_and_schema_discoverability",
                c_hj == 0
                and isinstance(hj, dict)
                and hj.get("command_count", 99) <= MAX_COMMANDS_THRESHOLD
                and len(COMMAND_SPECS) <= MAX_COMMANDS_THRESHOLD
                and hj.get("log_file") == str(log_file)
                and not log_file.exists(),
                expected_calls=1,
            )

            # 2. Offline validate + non-mutating --plan
            c_val, val_out = call(["validate", "--target-command", "run", "--command", "Write-Output 'eval-ok'"])
            c_plan, plan_out = call(["run", "--command", "Write-Output 'eval-plan'", "--plan"])
            jobs_after_plan = list((qdir / "jobs").glob("*.json"))
            record(
                "offline_validate_and_plan",
                c_val == 0 and val_out.get("ok") is True and c_plan == 0 and plan_out.get("planned") is True and len(jobs_after_plan) == 0,
                expected_calls=2,
            )

            # 3. Signed short-job roundtrip + deterministic same-ID resume
            argv_ok = [sys.executable, "-X", "utf8", "-c", "print('eval-short-ok')"]
            c_run1, run1 = call(["run", "--op-id", "op-eval-short-1", "--argv-json", json.dumps(argv_ok)])
            jobs_after_first = len(list((qdir / "jobs").glob("*.json")))
            c_run2, run2 = call(["run", "--op-id", "op-eval-short-1", "--argv-json", json.dumps(argv_ok)])
            jobs_after_resume = len(list((qdir / "jobs").glob("*.json")))
            record(
                "short_job_roundtrip_and_op_id_resume",
                launch_rc == 0
                and c_run1 == 0
                and run1.get("mac_verified") is True
                and "eval-short-ok" in str(run1.get("result", {}).get("stdout_preview", ""))
                and c_run2 == 0
                and run2.get("resumed") is True
                and run2.get("job_id") == run1.get("job_id")
                and jobs_after_first == jobs_after_resume == 1,
                expected_calls=2,
            )

            # 4. Status query + tampered MAC refused by both --job-id and --op-id
            jid = str(run1.get("job_id") or "")
            c_st_ok, st_ok = call(["status", "--op-id", "op-eval-short-1"])
            rpath = qdir / "results" / f"{jid}.json"
            rdata = json.loads(rpath.read_text(encoding="utf-8"))
            rdata["mac"] = "0" * 64
            rpath.write_text(json.dumps(rdata), encoding="utf-8")
            c_st_jid, st_jid = call(["status", "--job-id", jid])
            c_st_oid, st_oid = call(["status", "--op-id", "op-eval-short-1"])
            record(
                "status_and_tampered_mac_refused_both_ids",
                c_st_ok == 0
                and st_ok.get("mac_verified") is True
                and c_st_jid == 5
                and st_jid.get("lan_job_status", {}).get("outcome") == "refused"
                and c_st_oid == 5
                and st_oid.get("lan_job_status", {}).get("outcome") == "refused",
                expected_calls=3,
                error_recovery=True,
            )

            # 5. Non-replay of inconclusive interrupted submission
            argv_inf = [sys.executable, "-X", "utf8", "-c", "print('never-replay')"]
            _, plan_inf = call(["run", "--op-id", "op-eval-inflight", "--plan", "--argv-json", json.dumps(argv_inf)])
            req_digest = compute_request_digest(
                "run",
                "default",
                {
                    "command": plan_inf["transport_command"],
                    "dialect": plan_inf["dialect"],
                    "cwd": plan_inf["working_directory"],
                    "expected_cwd": plan_inf["expected_working_directory"],
                    "timeout": plan_inf["timeout_seconds"],
                    "max_output": plan_inf["max_output_bytes"],
                    "return_files": [],
                    "claims": [],
                },
            )
            StateStore(state_dir, target="default").upsert_operation(
                "op-eval-inflight",
                {"status": "submitting", "request_digest": req_digest, "job_id": None},
            )
            c_inf, inf_out = call(["run", "--op-id", "op-eval-inflight", "--argv-json", json.dumps(argv_inf)])
            record(
                "nonreplay_inconclusive_submission",
                c_inf == 3
                and inf_out.get("error", {}).get("code") == "op_id_unknown_in_flight"
                and inf_out.get("error", {}).get("details", {}).get("resubmit_performed") is False
                and len(list((qdir / "jobs").glob("*.json"))) == 1,
                expected_calls=2,
                error_recovery=True,
            )

            # 6. Packing/boundary refusals, UTF-8 command-file error handling, and secret redaction
            bad_file = tmp / "bad-utf8.txt"
            bad_file.write_bytes(bytes([255]))
            c_pack, pack_out = call(["run", "--command", "Write-Output 1; Write-Output 2"])
            c_git, git_out = call(["run", "--command", "git branch eval-new-branch"])
            c_utf8, utf8_out = call(["validate", "--target-command", "run", "--command-file", str(bad_file)])
            c_sec, _ = call(
                ["run", "--plan", "--argv-json", json.dumps(["tool", "--password", "EVAL_SENTINEL_SECRET"]), "--config", str(tmp / "absent.json")],
                include_common=False,
            )
            c_sec_log, _ = call(
                ["run", "--plan", "--argv-json", json.dumps(["tool", "--password", "EVAL_SENTINEL_SECRET"]), "--config", str(tmp / "absent.json"), "--log-file", str(log_file)],
                include_common=False,
            )
            log_text = log_file.read_text(encoding="utf-8") if log_file.is_file() else ""
            record(
                "boundaries_utf8_and_secret_redaction",
                c_pack == 2
                and pack_out.get("error", {}).get("code") == "packed_operation_refused"
                and c_git == 2
                and git_out.get("error", {}).get("code") == "boundary_git_delegation"
                and c_utf8 == 2
                and utf8_out.get("error", {}).get("code") == "command_file_unreadable"
                and c_sec == 2
                and c_sec_log == 2
                and "EVAL_SENTINEL_SECRET" not in log_text,
                expected_calls=5,
                error_recovery=True,
            )
        finally:
            stop_pids_in_state_dirs(worker_state_dirs)
            time.sleep(0.1)

    return finalize_eval_report(scenarios, call_counters, baseline_path=baseline_path, metrics_out=metrics_out)
