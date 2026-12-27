"""AC3, AC4, & AC5 tests: overview unresolved count, strict job-retry provenance/resume, and eval baseline."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.eval_approval import EVAL_ACTOR_ID  # noqa: E402
from t_gitlab.evals import EVAL_HEAD_SHA, EvalGitLabHarness  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, EXIT_INCOMPLETE, EXIT_INVALID, EXIT_UNKNOWN_MUTATION  # noqa: E402
from t_gitlab.state import StateStore, compute_op_request_digest  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/22"


class RealisticOverviewRetryAPI:
    def __init__(self) -> None:
        self.mr_sha = SHA_A
        self.mr_after_sha: str | None = None
        self.mr_get_n = 0
        self.disc_pages: dict[int, list[dict[str, Any]]] = {1: []}
        self.disc_fail_page2 = False
        self.mr_pipelines = [{"id": 55, "sha": SHA_A, "status": "failed"}]
        self.pipe_sha_override: dict[int, str] = {}
        self.jobs_by_id: dict[int, dict[str, Any]] = {
            102: {"id": 102, "name": "e2e", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            201: {"id": 201, "name": "lint", "stage": "test", "status": "success", "retried": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            202: {"id": 202, "name": "old-sha-job", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 54}, "commit": {"id": SHA_B}},
            203: {"id": 203, "name": "sibling-mr-job", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 99}, "commit": {"id": SHA_A}},
            204: {"id": 204, "name": "stale-attempt", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            205: {"id": 205, "name": "stale-attempt", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            206: {"id": 206, "name": "superseded-pipe-job", "stage": "test", "status": "failed", "retried": False, "pipeline": {"id": 53}, "commit": {"id": SHA_A}},
        }
        self.pipe_jobs: dict[int, list[dict[str, Any]]] = {
            55: [self.jobs_by_id[102], self.jobs_by_id[201], self.jobs_by_id[204], self.jobs_by_id[205]],
            54: [self.jobs_by_id[202]],
            53: [self.jobs_by_id[206]],
            99: [self.jobs_by_id[203]],
        }
        self.post_count = 0
        self.retry_outcome = "failed"
        self.jobs_incomplete = False

    def __call__(self, argv: list[str], *, input=None, **kwargs) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]

        if path.endswith("/merge_requests/22") and method == "GET":
            self.mr_get_n += 1
            sha = self.mr_after_sha if (self.mr_after_sha and self.mr_get_n >= 2) else self.mr_sha
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"iid": 22, "web_url": MR_URL, "state": "opened", "sha": sha}), stderr="")
        if path.endswith("/approvals"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"approved_by": []}), stderr="")
        if "/discussions?" in path and method == "GET":
            page = int(path.split("&page=")[1].split("&")[0])
            if page == 2 and self.disc_fail_page2:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 timeout")
            rows = self.disc_pages.get(page, [])
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/merge_requests/22/pipelines?" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr_pipelines if "&page=1" in path else []), stderr="")
        if "/pipelines/" in path and "/jobs" not in path and "/trigger_jobs" not in path and "/bridges" not in path:
            pid = int(path.rsplit("/", 1)[-1])
            sha = self.pipe_sha_override.get(pid, SHA_B if pid == 54 else self.mr_sha)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": pid, "sha": sha, "status": "failed"}), stderr="")
        if "/pipelines/" in path and "/jobs" in path:
            if self.jobs_incomplete:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 500 incomplete")
            pid = int(path.split("/pipelines/")[1].split("/")[0])
            rows = self.pipe_jobs.get(pid, []) if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/trigger_jobs" in path or "/bridges" in path:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if "/jobs/" in path and method == "GET":
            jid = int(path.rsplit("/", 1)[-1])
            job = self.jobs_by_id.get(jid)
            if not job:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 404 Not Found")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(job), stderr="")
        if path.endswith("/retry") and method == "POST":
            self.post_count += 1
            old_jid = int(path.split("/jobs/")[1].split("/")[0])
            old_j = self.jobs_by_id[old_jid]
            new_j = {**old_j, "id": 399, "status": self.retry_outcome}
            self.jobs_by_id[399] = new_j
            self.pipe_jobs[int(old_j["pipeline"]["id"])].append(new_j)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(new_j), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 {method} {path}")


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class FollowupOverviewRetryEvalTests(unittest.TestCase):
    def test_ac3_overview_multipage_unresolved_unknown_and_pinned_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]

            # 1) Multi-page discussions: 100 on page 1 (all resolved), 1 unresolved + 1 non-resolvable on page 2, 0 note bodies
            api = RealisticOverviewRetryAPI()
            p1 = [{"id": f"r-{i}", "notes": [{"id": i, "resolvable": True, "resolved": True, "body": "SECRET_BODY_P1"}]} for i in range(100)]
            p2 = [
                {"id": "u-1", "notes": [{"id": 900, "resolvable": True, "resolved": False, "body": "SECRET_BODY_P2"}]},
                {"id": "c-1", "notes": [{"id": 901, "resolvable": False, "resolved": None, "body": "General comment"}]},
            ]
            api.disc_pages = {1: p1, 2: p2}
            c0, o0 = _cli(["overview", "--url", MR_URL, *common], GitLabClient(runner=api))
            self.assertEqual(c0, 0)
            self.assertEqual(o0["discussions"], {"status": "known", "complete": True, "has_unresolved": True, "unresolved_count": 1, "resolvable_count": 101, "total_discussions": 101, "non_resolvable_count": 1})
            self.assertNotIn("SECRET_BODY", json.dumps(o0))

            # 2) All resolved -> has_unresolved=False, unresolved_count=0
            api.disc_pages = {1: [{"id": "r-only", "notes": [{"id": 1, "resolvable": True, "resolved": True, "body": "DONE"}]}]}
            c_zero, o_zero = _cli(["overview", "--url", MR_URL, *common], GitLabClient(runner=api))
            self.assertEqual(c_zero, 0)
            self.assertFalse(o_zero["discussions"]["has_unresolved"])
            self.assertEqual(o_zero["discussions"]["unresolved_count"], 0)

            # 3) Incomplete page 2 -> unknown + exit 6; non-boolean resolved state -> unknown + exit 6
            api.disc_pages = {1: p1, 2: p2}
            api.disc_fail_page2 = True
            c_inc, o_inc = _cli(["overview", "--url", MR_URL, *common], GitLabClient(runner=api))
            self.assertEqual(c_inc, EXIT_INCOMPLETE)
            self.assertEqual(o_inc["discussions"]["status"], "unknown")
            self.assertIsNone(o_inc["discussions"]["has_unresolved"])
            self.assertIsNone(o_inc["discussions"]["unresolved_count"])

            api_amb = RealisticOverviewRetryAPI()
            api_amb.disc_pages = {1: [{"id": "amb", "notes": [{"id": 1, "resolvable": True, "resolved": None, "body": "x"}]}]}
            c_amb, o_amb = _cli(["overview", "--url", MR_URL, *common], GitLabClient(runner=api_amb))
            self.assertEqual(c_amb, EXIT_INCOMPLETE)
            self.assertEqual(o_amb["discussions"]["status"], "unknown")

            # 4) Pinned CI mismatch (pipeline SHA != MR SHA) fails with exit 6 and drops job_retry action
            api_pin = RealisticOverviewRetryAPI()
            api_pin.pipe_sha_override[55] = SHA_B
            c_pin, o_pin = _cli(["overview", "--url", MR_URL, *common], GitLabClient(runner=api_pin))
            self.assertEqual(c_pin, EXIT_INCOMPLETE)
            self.assertFalse(o_pin["completeness"]["pinned"])
            self.assertNotIn("job_retry", [a["kind"] for a in o_pin["next_actions"]])

    def test_ac4_job_retry_provenance_rejections_separate_outcome_project_only_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            api = RealisticOverviewRetryAPI()
            api.mr_pipelines = [{"id": 53, "sha": SHA_A, "status": "failed"}, {"id": 54, "sha": SHA_B, "status": "failed"}, {"id": 55, "sha": SHA_A, "status": "failed"}]
            client = GitLabClient(runner=api)

            # All invalid/stale/cross-MR retries reject BEFORE any POST!
            for jid, expected_code in (
                ("201", "job_not_failed"),         # status=success
                ("202", "job_sha_mismatch"),       # old SHA_B
                ("203", "job_mr_mismatch"),        # sibling MR !99 pipeline with SAME SHA_A
                ("204", "job_stale_attempt"),      # older attempt superseded by 205
                ("206", "job_pipeline_superseded"),  # superseded pipeline 53 on same MR & SHA_A
            ):
                c_rej, o_rej = _cli(["job-retry", "--url", MR_URL, "--job-id", jid, *common], client)
                self.assertEqual(c_rej, EXIT_BLOCKED)
                self.assertEqual(o_rej["error"]["code"], expected_code)
            self.assertEqual(api.post_count, 0)

            # Separate identity/pipeline/SHA verification from execution outcome ('failed')
            c_ok, o_ok = _cli(["job-retry", "--url", MR_URL, "--job-id", "102", *common], client)
            self.assertEqual(c_ok, 0)
            self.assertEqual(o_ok["scope"], "mr")
            self.assertEqual(o_ok["mr_provenance"]["iid"], 22)
            self.assertTrue(o_ok["attempt_verification"]["identity_verified"])
            self.assertTrue(o_ok["attempt_verification"]["pipeline_verified"])
            self.assertTrue(o_ok["attempt_verification"]["sha_verified"])
            self.assertEqual(o_ok["outcome"], "failed")

            # Project-only retry is explicit without implying MR provenance
            api_proj = RealisticOverviewRetryAPI()
            c_pr, o_pr = _cli(["job-retry", "--host", "gitlab.corp.internal", "--project", "org/svc", "--job-id", "203", *common], GitLabClient(runner=api_proj))
            self.assertEqual(c_pr, 0)
            self.assertEqual(o_pr["scope"], "project")
            self.assertIsNone(o_pr["mr_provenance"])
            self.assertNotIn("overview", [a["kind"] for a in o_pr["next_actions"]])

            # Conservative resume: 2 newer attempts -> retry_reconcile_ambiguous (EXIT_UNKNOWN_MUTATION)
            api_amb = RealisticOverviewRetryAPI()
            api_amb.jobs_by_id[301] = {**api_amb.jobs_by_id[102], "id": 301, "status": "pending"}
            api_amb.jobs_by_id[302] = {**api_amb.jobs_by_id[102], "id": 302, "status": "running"}
            api_amb.pipe_jobs[55].extend([api_amb.jobs_by_id[301], api_amb.jobs_by_id[302]])
            store = StateStore(Path(tmp) / "s")
            params_rt = {"job_id": 102, "url": MR_URL, "plan": False}
            store.upsert_operation(
                "op-rt-amb",
                {
                    "command": "job-retry",
                    "mode": "lenovo-local",
                    "params": params_rt,
                    "request_digest": compute_op_request_digest("job-retry", params_rt),
                    "pre_write": {"old_job_id": 102, "expected_sha": SHA_A, "existing_job_ids": [102]},
                    "status": "unknown",
                },
            )
            c_ra, o_ra = _cli(["resume", "--op-id", "op-rt-amb", *common], GitLabClient(runner=api_amb))
            self.assertEqual(c_ra, EXIT_UNKNOWN_MUTATION)
            self.assertIsNone(o_ra["applied"])
            self.assertEqual(o_ra["error"]["code"], "retry_reconcile_ambiguous")

    def test_offline_eval_approve_uses_devplatform_uuid(self) -> None:
        h = EvalGitLabHarness()
        c = GitLabClient(runner=h)
        args = ("eval-agent", "team%2Fapp", 12, EVAL_HEAD_SHA)
        self.assertEqual(h.resolve_actor_id(c, *args), EVAL_ACTOR_ID)
        h.devplatform_user["attributes"] = {}
        self.assertEqual(h.resolve_actor_id(c, *args), EVAL_ACTOR_ID)
        h.post_approval(c, "team%2Fapp", 12, EVAL_HEAD_SHA, EVAL_ACTOR_ID)
        snap = h.read_devplatform(c, "team%2Fapp", 12, EVAL_HEAD_SHA)
        self.assertEqual(snap["approved_by"], [{"user": {"id": EVAL_ACTOR_ID, "username": "eval-agent"}}])
        native = h(["--method", "POST", "/projects/team%2Fapp/merge_requests/12/approve"], stdin=subprocess.DEVNULL)
        self.assertNotEqual(native.returncode, 0)
        self.assertEqual(len(h.native_approve_posts), 1)

    def test_ac5_eval_compares_last_jsonl_run_and_appends_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metrics = root / "eval-metrics.jsonl"
            log = ["--log-file", str(root / "l.jsonl")]

            prior = [{"metrics": {"pass_rate": rate}} for rate in (0.5, 1.0)]
            metrics.write_text("".join(json.dumps(row) + "\n" for row in prior) + "\n", encoding="utf-8")
            c1, o1 = _cli(["eval", "--baseline", str(metrics), "--metrics-out", str(metrics), *log])
            self.assertEqual(c1, 0)
            self.assertEqual(o1["baseline_comparison"]["baseline_pass_rate"], 1.0)
            self.assertFalse(o1["baseline_comparison"]["regressed"])
            rows = [json.loads(line) for line in metrics.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(rows, [*prior, o1])
            approve_eval = next(s for s in o1["scenarios"] if s["name"] == "approve_sha_pin_and_drift")
            self.assertTrue(approve_eval["passed"])
            self.assertTrue(next(s for s in o1["scenarios"] if s["name"] == "approve_noncorporate_blocked")["passed"])

    def test_ac5_invalid_baselines_skip_scenarios(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("t_gitlab.evals.EvalGitLabHarness") as harness:
            root = Path(tmp)
            metrics = root / "metrics.jsonl"
            log = ["--log-file", str(root / "l.jsonl"), "--metrics-out", str(metrics)]
            # Missing & malformed baselines fail explicitly with EXIT_INVALID
            c_miss, o_miss = _cli(["eval", "--baseline", str(root / "missing.jsonl"), *log])
            self.assertEqual(c_miss, EXIT_INVALID)
            self.assertEqual(o_miss["error"]["code"], "eval_baseline_missing")

            for name, content in (
                ("empty.jsonl", "\n   \n"),
                ("bad_last.jsonl", json.dumps({"pass_rate": 0.5}) + "\n{truncated"),
                ("missing_rate.json", json.dumps({"metrics": {}})),
                ("bool_rate.json", json.dumps({"pass_rate": True})),
                ("range_rate.json", json.dumps({"metrics": {"pass_rate": 1.5}})),
            ):
                p = root / name
                p.write_text(content, encoding="utf-8")
                c_bad, o_bad = _cli(["eval", "--baseline", str(p), *log])
                self.assertEqual(c_bad, EXIT_INVALID, msg=name)
                self.assertEqual(o_bad["error"]["code"], "eval_baseline_malformed", msg=name)
            harness.assert_not_called()
            self.assertFalse(metrics.exists())


if __name__ == "__main__":
    unittest.main()
