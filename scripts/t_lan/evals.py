"""Standalone on-demand offline fixture agent evals for t-lan (not run in CI/pre-commit)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import EVAL_SCHEMA_VERSION, TARGETS_CONFIG_SCHEMA
from ._eval_fixtures import (
    find_dead_pid,
    init_queue_dirs,
    load_baseline_pass_rate,
    make_worker_cfg,
    plant_claim,
    stop_pids_in_state_dirs,
    write_key,
)
from ._foundation import worker_launch
from .spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD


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
    """Run all standalone offline fixture agent evals with call, recovery, and baseline metrics."""
    from .cli import main as cli_main

    if baseline_path:
        load_baseline_pass_rate(baseline_path)

    scenarios: list[dict[str, Any]] = []
    call_counters = {"total": 0, "ok": 0, "error": 0, "expected": 0}
    worker_state_dirs: list[Path] = []
    launcher_proc: subprocess.Popen[str] | None = None
    launcher_stop_file: Path | None = None

    with tempfile.TemporaryDirectory(prefix="t-lan-eval-", ignore_cleanup_errors=True) as tmp_str:
        tmp = Path(tmp_str)
        workdir = tmp / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        state_dir = tmp / "t-lan-state"
        log_file = tmp / "logs" / "eval.jsonl"
        trigger_dir = tmp / "host-launcher-triggers"
        trigger_dir.mkdir(parents=True, exist_ok=True)

        targets_cfg: dict[str, Any] = {}
        keys: dict[str, bytes] = {}
        wcfgs: dict[str, Path] = {}
        for name in ("alpha", "beta"):
            qdir = tmp / f"queue-{name}"
            init_queue_dirs(qdir)
            kpath = tmp / "keys" / f"{name}.key"
            keys[name] = write_key(kpath)
            w_state = tmp / f"wstate-{name}"
            worker_state_dirs.append(w_state)
            wcfg_path = make_worker_cfg(
                tmp,
                name,
                queue_dir=qdir,
                shared_dir=tmp / f"shared-{name}",
                key_file=kpath,
                trash_dir=tmp / f"trash-{name}",
                state_dir=w_state,
                cwd=workdir,
            )
            wcfgs[name] = wcfg_path
            targets_cfg[name] = {
                "queue_dir": str(qdir),
                "key_file": str(kpath),
                "key_format": "raw",
                "lenovo_checkout": str(Path(__file__).resolve().parents[2]),
                "lenovo_python": sys.executable,
                "worker_config": str(wcfg_path),
                "worker_state_dir": str(w_state),
                "host_launcher": {"mode": "local_service", "trigger_dir": str(trigger_dir)},
                "wait": 8.0,
                "poll": 0.1,
                "job_timeout": 30,
                "max_output": 65536,
            }

        cfg_path = tmp / "targets.json"
        cfg_path.write_text(
            json.dumps({"schema": TARGETS_CONFIG_SCHEMA, "default_target": "alpha", "targets": targets_cfg}),
            encoding="utf-8",
        )
        allowlist_path = tmp / "launcher-allowlist.json"
        allowlist_path.write_text(json.dumps({k: str(v) for k, v in wcfgs.items()}), encoding="utf-8")
        launcher_stop_file = tmp / "launcher.stop"

        common = ["--config", str(cfg_path), "--state-dir", str(state_dir), "--log-file", str(log_file)]
        scen_calls = {"n": 0, "err": 0, "bytes": 0}

        def call(argv: list[str], *, include_common: bool = True) -> tuple[int, Any]:
            full_argv = [*argv, *common] if include_common else list(argv)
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
            # Provision Lenovo-side healthy secondary (alpha) and out-of-Job-Object host launcher before Dell calls.
            saved_role = os.environ.get("T_LAN_HOST_ROLE")
            saved_auth = os.environ.get("T_LAN_PID_AUTHORITY")
            os.environ["T_LAN_HOST_ROLE"] = "lenovo"
            os.environ["T_LAN_PID_AUTHORITY"] = "lenovo"
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    alpha_launch_rc = worker_launch.main(["--config", str(wcfgs["alpha"])])
            finally:
                if saved_role is None:
                    os.environ.pop("T_LAN_HOST_ROLE", None)
                else:
                    os.environ["T_LAN_HOST_ROLE"] = saved_role
                if saved_auth is None:
                    os.environ.pop("T_LAN_PID_AUTHORITY", None)
                else:
                    os.environ["T_LAN_PID_AUTHORITY"] = saved_auth
            lenovo_env = os.environ.copy()
            lenovo_env["T_LAN_HOST_ROLE"] = "lenovo"
            lenovo_env["T_LAN_PID_AUTHORITY"] = "lenovo"
            host_local_script = Path(__file__).resolve().with_name("host_local.py")
            launcher_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(host_local_script),
                    "serve-launcher",
                    "--trigger-dir",
                    str(trigger_dir),
                    "--allowlist-file",
                    str(allowlist_path),
                    "--stop-file",
                    str(launcher_stop_file),
                    "--poll",
                    "0.05",
                ],
                env=lenovo_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )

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
            c_val, val_out = call(["validate", "--target-command", "run", "--target", "alpha", "--command", "Write-Output 'eval-ok'"])
            c_plan, plan_out = call(["run", "--target", "alpha", "--command", "Write-Output 'eval-plan'", "--plan"])
            alpha_jobs_after_plan = list((tmp / "queue-alpha" / "jobs").glob("*.json"))
            record(
                "offline_validate_and_plan",
                c_val == 0 and val_out.get("ok") is True and c_plan == 0 and plan_out.get("planned") is True and len(alpha_jobs_after_plan) == 0,
                expected_calls=2,
            )

            # 3. AC1 + idempotent --op-id resume on healthy secondary
            argv_ok = [sys.executable, "-X", "utf8", "-c", "print('eval-short-ok')"]
            c_run1, run1 = call(["run", "--target", "alpha", "--op-id", "op-eval-short-1", "--argv-json", json.dumps(argv_ok)])
            jobs_after_first = len(list((tmp / "queue-alpha" / "jobs").glob("*.json")))
            c_run2, run2 = call(["run", "--target", "alpha", "--op-id", "op-eval-short-1", "--argv-json", json.dumps(argv_ok)])
            jobs_after_resume = len(list((tmp / "queue-alpha" / "jobs").glob("*.json")))
            record(
                "short_job_roundtrip_and_op_id_resume",
                alpha_launch_rc == 0
                and c_run1 == 0
                and run1.get("mac_verified") is True
                and "eval-short-ok" in str(run1.get("result", {}).get("stdout_preview", ""))
                and c_run2 == 0
                and run2.get("resumed") is True
                and jobs_after_first == jobs_after_resume == 1,
                expected_calls=2,
            )

            # 4. AC2 split guidance & Jira/Git/GitLab boundaries
            c_pack, pack_out = call(["run", "--target", "alpha", "--command", "Write-Output 1; Write-Output 2"])
            c_git, git_out = call(["run", "--target", "alpha", "--command", "git add example.txt"])
            c_glab, glab_out = call(["run", "--target", "alpha", "--command", "glab mr view 12"])
            c_jira, jira_out = call(["run", "--target", "alpha", "--command", "t-jira read LEL-1"])
            record(
                "split_guidance_and_domain_boundaries",
                c_pack == 2
                and pack_out.get("error", {}).get("code") == "packed_operation_refused"
                and pack_out.get("next_actions", [{}])[0].get("kind") == "pipeline"
                and c_git == 2
                and git_out.get("error", {}).get("code") == "boundary_git_delegation"
                and c_glab == 2
                and glab_out.get("error", {}).get("code") == "boundary_gitlab_delegation"
                and c_jira == 2
                and jira_out.get("error", {}).get("code") == "boundary_jira_delegation",
                expected_calls=4,
                error_recovery=True,
            )

            # 5. AC2 pipeline per-step verify & dependency stop without running step-3
            steps = [
                {"id": "pub-step", "argv": [sys.executable, "-X", "utf8", "-c", "print('PUB_CALLER_OWNED')"]},
                {"id": "fail-step", "depends_on": ["pub-step"], "argv": [sys.executable, "-X", "utf8", "-c", "import sys; sys.exit(1)"]},
                {"id": "blocked-step", "depends_on": ["fail-step"], "argv": [sys.executable, "-X", "utf8", "-c", "print('SHOULD_NOT_RUN')"]},
            ]
            c_pipe, pipe_out = call(["pipeline", "--target", "alpha", "--op-id", "op-eval-pipe-1", "--steps-json", json.dumps(steps)])
            p_steps = pipe_out.get("steps") or []
            record(
                "pipeline_verify_and_dependency_stop",
                c_pipe == 1
                and pipe_out.get("stopped_at_step") == "fail-step"
                and pipe_out.get("publication_contents_caller_owned") is True
                and len(p_steps) == 3
                and p_steps[0].get("status") == "completed"
                and p_steps[1].get("status") == "failed"
                and p_steps[2].get("status") == "skipped_dependency_halted"
                and p_steps[2].get("job_id") is None,
                expected_calls=1,
            )

            # 6. AC3 dual queue independence + cross-target refusal
            beta_q = tmp / "queue-beta"
            dead_jid = plant_claim(beta_q, keys["beta"], workdir, owner_pid=find_dead_pid(), child_pid=find_dead_pid())
            c_diag, diag_out = call(["diagnose", "--all-targets"])
            c_can_a, can_a = call(["canary", "--target", "alpha"])
            c_x, x_out = call(["status", "--target", "beta", "--op-id", "op-eval-short-1"])
            record(
                "multi_queue_independence",
                c_diag == 0
                and diag_out.get("isolation_verified") is True
                and "alpha" in diag_out.get("healthy_targets", [])
                and "beta" in diag_out.get("degraded_targets", [])
                and c_can_a == 0
                and can_a.get("queue_verified") is True
                and c_x == 2
                and x_out.get("error", {}).get("code") == "target_mismatch",
                expected_calls=3,
            )

            # 7. AC3+AC4 host-bound recovery via --via secondary: wrong-host refusal, live-owner refusal, crash settlement
            active_lock_dir = tmp / "active-work"
            active_lock_dir.mkdir(parents=True, exist_ok=True)
            live_jid = plant_claim(beta_q, keys["beta"], active_lock_dir, owner_pid=os.getpid(), cmd="Write-Output 'active'")
            c_wrong_rec, wrong_rec = call(["recover", "--target", "beta", "--job-id", dead_jid, "--plan"])
            c_live, live_out = call(["recover", "--target", "beta", "--job-id", live_jid, "--via", "alpha"])
            c_rplan, rplan_out = call(["recover", "--target", "beta", "--job-id", dead_jid, "--via", "alpha", "--plan"])
            c_rset, rset_out = call(["recover", "--target", "beta", "--job-id", dead_jid, "--via", "alpha", "--settle-crash"])
            record(
                "unknown_first_crash_recovery",
                c_wrong_rec == 2
                and wrong_rec.get("error", {}).get("code") == "host_authority_refused"
                and c_live == 3
                and live_out.get("recovery_action") == "refused_owner_active"
                and live_out.get("lock_preserved") is True
                and c_rplan == 0
                and rplan_out.get("eligible_for_crash_settlement") is True
                and c_rset == 0
                and rset_out.get("recovery_settled") is True
                and rset_out.get("dell_verified_settlement") is True
                and rset_out.get("job_status") == "error"
                and rset_out.get("job_terminal_outcome") == "unknown"
                and rset_out.get("release_published") is True
                and rset_out.get("resubmit_performed") is False,
                expected_calls=4,
                error_recovery=True,
            )

            # 8. AC5 host-bound worker-start (--via secondary) vs bound signed canary + resume
            c_wrong_ws, wrong_ws = call(["worker-start", "--target", "beta"])
            c_ws_b, ws_b = call(["worker-start", "--target", "beta", "--via", "alpha"])
            c_can_b1, can_b1 = call(["canary", "--target", "beta", "--op-id", "op-eval-can-beta"])
            c_can_b2, can_b2 = call(["canary", "--target", "beta", "--op-id", "op-eval-can-beta"])
            record(
                "worker_launch_vs_bound_canary",
                c_wrong_ws == 2
                and wrong_ws.get("error", {}).get("code") == "host_authority_refused"
                and c_ws_b == 0
                and ws_b.get("process_started") is True
                and ws_b.get("launcher_outside_job_object") is True
                and ws_b.get("job_outcome") == "not-evaluated"
                and ws_b.get("queue_verified") is False
                and c_can_b1 == 0
                and can_b1.get("queue_verified") is True
                and "beta" in str(can_b1.get("canary_marker", ""))
                and c_can_b2 == 0
                and can_b2.get("queue_verified") is True
                and can_b2.get("resumed") is True,
                expected_calls=4,
                error_recovery=True,
            )
        finally:
            if launcher_stop_file is not None:
                with contextlib.suppress(OSError):
                    launcher_stop_file.write_text("stop", encoding="utf-8")
            if launcher_proc is not None and launcher_proc.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    launcher_proc.wait(timeout=2)
                if launcher_proc.poll() is None:
                    launcher_proc.kill()
            stop_pids_in_state_dirs(worker_state_dirs)
            time.sleep(0.15)

    return finalize_eval_report(scenarios, call_counters, baseline_path=baseline_path, metrics_out=metrics_out)
