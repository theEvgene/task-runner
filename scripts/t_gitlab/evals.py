"""Standalone on-demand offline agent evals for t-gitlab (not run in CI or pre-commit)."""

from __future__ import annotations

import io
import contextlib
import json
import math
import subprocess
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import EVAL_SCHEMA_VERSION
from .gitlab_client import GitLabClient
from .models import EXIT_INVALID, TGitlabError
from .spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD

EVAL_MR_URL = "https://gitlab.corp.internal/team/app/-/merge_requests/12"
EVAL_HEAD_SHA = "a" * 40
EVAL_NEW_SHA = "b" * 40
EVAL_BASE_SHA = "0" * 40
EVAL_START_SHA = "1" * 40
EVAL_MAIN_TIP = "c" * 40
EVAL_REBASED_SHA = "d" * 40


class EvalGitLabHarness:
    """In-memory GitLab double covering full t-gitlab review, CI, and rebase scenarios."""

    def __init__(self) -> None:
        self.user = {"id": 7, "username": "eval-agent"}
        self.head_sha = EVAL_HEAD_SHA
        self.project_info = {"id": 10, "default_branch": "main"}
        self.branch_commit_id = EVAL_HEAD_SHA
        self.target_tip_sha = EVAL_HEAD_SHA
        self.rebase_in_progress = False
        self.rebase_put_count = 0
        self.mr: dict[str, Any] = {
            "iid": 12,
            "web_url": EVAL_MR_URL,
            "state": "opened",
            "draft": True,
            "title": "Draft: feat(ci): harden bridge",
            "description": "Initial summary",
            "source_branch": "feat/eval",
            "target_branch": "main",
            "sha": EVAL_HEAD_SHA,
            "squash": True,
            "force_remove_source_branch": False,
            "rebase_in_progress": False,
            "has_conflicts": False,
            "merge_error": None,
            "diff_refs": {"base_sha": EVAL_BASE_SHA, "start_sha": EVAL_START_SHA, "head_sha": EVAL_HEAD_SHA},
        }
        self.approved_by: list[dict[str, Any]] = []
        self.discussions: list[dict[str, Any]] = [
            {
                "id": "d-open-1",
                "individual_note": False,
                "notes": [
                    {
                        "id": 50,
                        "author": {"username": "reviewer", "bot": False},
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "body": "Please double check error exit code.",
                    }
                ],
            }
        ]
        self.diffs: list[dict[str, Any]] = [
            {
                "old_path": "app.py",
                "new_path": "app.py",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": False,
                "collapsed": False,
                "too_large": False,
                "diff": "@@ -10,3 +10,3 @@\n line10\n-old11\n+new11\n line12\n",
            }
        ]
        self.jobs: list[dict[str, Any]] = [
            {
                "id": 300,
                "name": "unit-tests",
                "stage": "test",
                "status": "failed",
                "allow_failure": False,
                "web_url": "https://gitlab.corp.internal/team/app/-/jobs/300",
                "pipeline": {"id": 90},
                "commit": {"id": EVAL_HEAD_SHA},
            }
        ]
        self.next_id = 600
        self.post_count = 0
        self.drop_next_reply_error = False

    def __call__(self, argv: list[str], *, input=None, **kwargs) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        assert kwargs.get("stdin") == subprocess.DEVNULL
        body = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8")) if "--input" in argv else {}
        if method == "POST":
            self.post_count += 1

        def _ok(payload: Any) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

        if path == "/user":
            return _ok(self.user)
        if path.endswith("/projects/team%2Fapp") and method == "GET":
            return _ok(self.project_info)
        if "/repository/branches/main" in path:
            return _ok({"commit": {"id": self.target_tip_sha}})
        if "/repository/branches/" in path:
            return _ok({"commit": {"id": self.branch_commit_id}})
        if "/repository/merge_base" in path:
            anc = self.target_tip_sha if (self.mr["sha"] == EVAL_REBASED_SHA and self.target_tip_sha in path and EVAL_REBASED_SHA in path) else EVAL_BASE_SHA
            return _ok({"id": anc})
        if "/merge_requests?state=opened" in path:
            return _ok([self.mr])
        if "/merge_requests/12/rebase" in path and method == "PUT":
            self.rebase_put_count += 1
            self.rebase_in_progress = True
            self.mr["rebase_in_progress"] = True
            return _ok({"rebase_in_progress": True})
        if "/merge_requests/12" in path and method == "GET" and not any(s in path for s in ("/approvals", "/versions", "/diffs", "/discussions", "/pipelines")):
            return _ok(self.mr)
        if path.endswith("/merge_requests/12") and method == "PUT":
            if "title" in body:
                self.mr["title"] = body["title"]
                self.mr["draft"] = body["title"].lower().startswith("draft:")
            if body.get("state_event") == "close":
                self.mr["state"] = "closed"
            return _ok(self.mr)
        if path.endswith("/approvals"):
            return _ok({"approved_by": self.approved_by})
        if path.endswith("/approve") and method == "POST":
            self.approved_by = [{"user": self.user}]
            return _ok({"id": 12})
        if "/versions?" in path:
            return _ok([{"id": 1, "overflow": False}] if "&page=1" in path else [])
        if "/diffs?" in path:
            return _ok(self.diffs if "&page=1" in path else [])
        if "/discussions?" in path and method == "GET":
            return _ok(self.discussions if "&page=1" in path else [])
        if path.endswith("/discussions/d-open-1") and method == "GET":
            return _ok(self.discussions[0])
        if path.endswith("/discussions/d-open-1") and method == "PUT":
            for n in self.discussions[0]["notes"]:
                if n.get("resolvable"):
                    n["resolved"] = bool(body.get("resolved"))
            return _ok(self.discussions[0])
        if path.endswith("/discussions/d-open-1/notes") and method == "POST":
            self.next_id += 1
            note = {
                "id": self.next_id,
                "author": self.user,
                "system": False,
                "resolvable": True,
                "resolved": False,
                "body": body["body"],
            }
            self.discussions[0]["notes"].append(note)
            if self.drop_next_reply_error:
                self.drop_next_reply_error = False
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="connection dropped")
            return _ok(note)
        if path.endswith("/discussions") and method == "POST":
            self.next_id += 1
            disc = {
                "id": f"d-inline-{self.next_id}",
                "individual_note": False,
                "notes": [
                    {
                        "id": self.next_id,
                        "author": self.user,
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "body": body["body"],
                        "position": body["position"],
                    }
                ],
            }
            self.discussions.append(disc)
            return _ok(disc)
        if "/discussions/d-inline-" in path and method == "GET":
            did = path.rsplit("/", 1)[-1]
            return _ok(next((d for d in self.discussions if d["id"] == did), {}))
        if "/pipelines?" in path:
            return _ok([{"id": 90, "sha": self.head_sha, "status": "failed"}] if "&page=1" in path else [])
        if path.endswith("/pipelines/90") and method == "GET":
            return _ok({"id": 90, "sha": self.head_sha, "status": "failed"})
        if "/pipelines/90/jobs" in path:
            return _ok(self.jobs if "&page=1" in path else [])
        if "/trigger_jobs" in path or "/bridges" in path:
            return _ok([])
        if path.endswith("/jobs/300") and method == "GET":
            return _ok(self.jobs[0])
        if path.endswith("/jobs/300/trace") and method == "GET":
            trace = "\x1b[31mFAIL\x1b[0m token glpat-secret12345678\nline 2\n"
            return subprocess.CompletedProcess(argv, 0, stdout=trace, stderr="")
        if path.endswith("/jobs/300/retry") and method == "POST":
            retried = dict(self.jobs[0], id=301, status="pending")
            self.jobs.append(retried)
            return _ok(retried)
        if path.endswith("/jobs/301") and method == "GET":
            return _ok(next((j for j in self.jobs if j["id"] == 301), {}))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 mock {method} {path}")


def _load_baseline_pass_rate(baseline_path: str) -> float:
    bfile = Path(baseline_path)
    if not bfile.is_file():
        raise TGitlabError("eval_baseline_missing", f"Eval baseline file not found: {baseline_path}", exit_code=EXIT_INVALID)
    try:
        raw = bfile.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise TGitlabError("eval_baseline_malformed", f"Cannot read eval baseline: {exc}", exit_code=EXIT_INVALID) from exc
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        raise TGitlabError("eval_baseline_malformed", f"Eval baseline is empty: {baseline_path}", exit_code=EXIT_INVALID)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        try:
            obj = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise TGitlabError("eval_baseline_malformed", f"Malformed eval baseline JSON/JSONL: {exc}", exit_code=EXIT_INVALID) from exc
    if not isinstance(obj, dict):
        raise TGitlabError("eval_baseline_malformed", "Eval baseline entry must be a JSON object", exit_code=EXIT_INVALID)
    metrics = obj.get("metrics")
    if isinstance(metrics, dict) and "pass_rate" in metrics:
        rate_raw = metrics["pass_rate"]
    elif "pass_rate" in obj:
        rate_raw = obj["pass_rate"]
    else:
        raise TGitlabError("eval_baseline_malformed", "Eval baseline missing metrics.pass_rate or pass_rate", exit_code=EXIT_INVALID)
    if type(rate_raw) is bool or not isinstance(rate_raw, (int, float)) or not math.isfinite(float(rate_raw)) or not (0.0 <= float(rate_raw) <= 1.0):
        raise TGitlabError("eval_baseline_malformed", f"Invalid baseline pass_rate: {rate_raw!r}", exit_code=EXIT_INVALID)
    return float(rate_raw)


def run_evals(
    *,
    baseline_path: str | None = None,
    metrics_out: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Run all standalone offline agent eval scenarios with call/error/extra-action metrics."""
    from .cli import main as cli_main

    harness = EvalGitLabHarness()
    client = GitLabClient(runner=harness)
    scenarios: list[dict[str, Any]] = []
    call_counters = {"total": 0, "ok": 0, "error": 0, "expected": 0}

    with tempfile.TemporaryDirectory() as tmp:
        state_dir = str(Path(tmp) / "state")
        chunk_dir = str(Path(tmp) / "chunks")
        log_file = str(Path(tmp) / "logs" / "eval.jsonl")
        common = ["--state-dir", state_dir, "--chunk-dir", chunk_dir, "--log-file", log_file]
        scen_calls = {"n": 0, "err": 0, "bytes": 0}

        def call(argv: list[str]) -> tuple[int, Any]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main([*argv, *common], client=client)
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
                    "passed": passed,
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

        # 1. Help & command cap
        c_hj, hj = call(["--help", "--json"])
        record("help_and_schema_discoverability", c_hj == 0 and isinstance(hj, dict) and len(COMMAND_SPECS) <= MAX_COMMANDS_THRESHOLD, expected_calls=1)

        # 2. Offline validate
        c_val, _ = call(["validate", "--target-command", "approve", "--url", EVAL_MR_URL, "--expected-sha", EVAL_HEAD_SHA])
        record("offline_validation", c_val == 0, expected_calls=1)

        # 3. Discussions -> reply -> resolve
        c_d, d_out = call(["discussions", "--url", EVAL_MR_URL, "--unresolved"])
        c_r, r_out = call(["reply", "--url", EVAL_MR_URL, "--discussion-id", "d-open-1", "--body", "Checked exit=1."])
        c_s, s_out = call(["resolve", "--url", EVAL_MR_URL, "--discussion-id", "d-open-1", "--resolved"])
        record("discussions_reply_resolve", c_d == 0 and d_out["summary"]["total_discussions"] == 1 and c_r == 0 and r_out["verified"] and c_s == 0 and s_out["resolved"] is True, expected_calls=3)

        # 4. Strict inline comment position (added works, outside rejected without moving)
        c_ok, ok_out = call(["comment-line", "--url", EVAL_MR_URL, "--path", "app.py", "--new-line", "11", "--expected-sha", EVAL_HEAD_SHA, "--body", "Good fix."])
        c_bad, bad_out = call(["comment-line", "--url", EVAL_MR_URL, "--path", "app.py", "--new-line", "99", "--expected-sha", EVAL_HEAD_SHA, "--body", "Bad line."])
        record("inline_comment_strict_position", c_ok == 0 and ok_out["position"]["new_line"] == 11 and c_bad == 1 and bad_out["error"]["code"] == "invalid_diff_position", expected_calls=2, error_recovery=True)

        # 5. Approve SHA drift returns both SHAs + diff action; matching SHA succeeds
        c_ap_bad, ap_bad = call(["approve", "--url", EVAL_MR_URL, "--expected-sha", EVAL_NEW_SHA])
        c_ap_ok, ap_ok = call(["approve", "--url", EVAL_MR_URL, "--expected-sha", EVAL_HEAD_SHA])
        record("approve_sha_pin_and_drift", c_ap_bad == 1 and ap_bad["error"]["details"]["observed_sha"] == EVAL_HEAD_SHA and ap_bad["next_actions"][0]["kind"] == "diff" and c_ap_ok == 0 and ap_ok["verified"], expected_calls=2, error_recovery=True)

        # 6. Existing MR differences + set-draft + immediate close
        c_mr, mr_out = call(["create-mr", "--host", "gitlab.corp.internal", "--project", "team/app", "--source-branch", "feat/eval", "--expected-sha", EVAL_HEAD_SHA, "--title", "feat(ci): harden bridge", "--ready"])
        c_dr, _ = call(["set-draft", "--url", EVAL_MR_URL, "--ready"])
        c_cl, cl_out = call(["close-mr", "--url", EVAL_MR_URL])
        record("mr_differences_draft_and_close", c_mr == 0 and mr_out["already_exists"] and len(mr_out["differences"]) >= 2 and c_dr == 0 and c_cl == 0 and cl_out["mr"]["state"] == "closed", expected_calls=3)

        # 7. CI overview + ANSI-stripped/redacted job-log + retry confirming new attempt
        c_ov, ov_out = call(["overview", "--url", EVAL_MR_URL])
        c_lg, lg_out = call(["job-log", "--url", EVAL_MR_URL, "--job-id", "300"])
        c_rt, rt_out = call(["job-retry", "--url", EVAL_MR_URL, "--job-id", "300"])
        log_chunk_code, log_chunk = call(["read-chunk", "--handle", lg_out["chunks"]["handle"], "--chunk", "1"])
        secret_leaked = "glpat-secret12345678" in json.dumps(lg_out) or "glpat-secret12345678" in json.dumps(log_chunk)
        record("ci_overview_log_and_retry", c_ov == 0 and ov_out["pipeline"]["failed_job_ids"] == [300] and c_lg == 0 and log_chunk_code == 0 and not secret_leaked and c_rt == 0 and rt_out["new_job_id"] == 301, expected_calls=4)

        harness.mr["detailed_merge_status"] = "status_checks_must_pass"
        c_block, block_out = call(["overview", "--url", EVAL_MR_URL])
        record("overview_status_checks_block", c_block == 0 and block_out["mergeability"]["block_reason"] == "status_checks_must_pass", expected_calls=1)

        temp_repo = Path(tmp) / "repo"
        temp_repo.mkdir()
        subprocess.run(["git", "init"], cwd=temp_repo, check=True, capture_output=True)
        for i in range(2):
            (temp_repo / "fixture.txt").write_text(str(i), encoding="utf-8")
            subprocess.run(["git", "add", "fixture.txt"], cwd=temp_repo, check=True, capture_output=True)
            subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-m", f"fixture {i}"], cwd=temp_repo, check=True, capture_output=True)
        with contextlib.chdir(temp_repo):
            c_plan, plan_out = call(["apply-commit", "--url", EVAL_MR_URL, "--commit", "HEAD", "--plan"])
        record("apply_commit_plan", c_plan == 0 and plan_out.get("planned") is True, expected_calls=1)

        # 8. Interruption reconciliation by op-id without duplicate POST
        harness.discussions[0]["notes"][0]["resolved"] = False
        harness.drop_next_reply_error = True
        c_drop, _ = call(["reply", "--url", EVAL_MR_URL, "--discussion-id", "d-open-1", "--body", "Unique reconciled message.", "--op-id", "op-eval-rec"])
        posts_before = harness.post_count
        c_rec, rec_out = call(["resume", "--op-id", "op-eval-rec"])
        posts_after = harness.post_count
        record("op_id_reconcile_no_duplicate", c_drop == 5 and c_rec == 5 and rec_out.get("error", {}).get("code") == "reply_ownership_unconfirmed" and rec_out.get("applied") is None and not rec_out.get("verified") and not rec_out.get("note_url") and posts_after == posts_before, expected_calls=2, error_recovery=True)

        # 9. Rebase MR onto target tip + async resume without duplicate PUT (AC11)
        harness.mr["state"] = "opened"
        harness.target_tip_sha = EVAL_MAIN_TIP
        c_rb_wait, _ = call(["rebase", "--url", EVAL_MR_URL, "--expected-sha", EVAL_HEAD_SHA, "--op-id", "op-eval-rebase"])
        harness.mr["rebase_in_progress"] = False
        harness.mr["sha"] = EVAL_REBASED_SHA
        harness.branch_commit_id = EVAL_REBASED_SHA
        puts_before = harness.rebase_put_count
        c_rb_ok, rb_ok = call(["resume", "--op-id", "op-eval-rebase"])
        puts_after = harness.rebase_put_count
        record(
            "rebase_onto_target_and_resume_no_duplicate",
            c_rb_wait == 5 and c_rb_ok == 0 and rb_ok.get("ancestry_verified") is True and rb_ok.get("source_branch") == "feat/eval" and rb_ok.get("target_branch") == "main" and puts_after == puts_before,
            expected_calls=2,
            error_recovery=True,
        )

    passed_count = sum(1 for s in scenarios if s["passed"])
    total = len(scenarios)
    pass_rate = round(passed_count / total, 4) if total else 0.0
    recovery_scenarios = [s for s in scenarios if s["error_recovery"]]
    recovery_passed = sum(1 for s in recovery_scenarios if s["passed"])
    baseline_comparison: dict[str, Any] | None = None
    regressed = False

    if baseline_path:
        base_rate = _load_baseline_pass_rate(baseline_path)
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
