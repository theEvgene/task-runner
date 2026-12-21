"""Tests for CI overview, separate SHA-pinned job-log, retry verification, diff limits, and evals."""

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

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/22"
CORPORATE_MR_URL = "https://gitlab.tcsbank.ru/org/svc/-/merge_requests/22"


class FakeCIAPI:
    def __init__(self) -> None:
        self.mr_sha = SHA_A
        self.has_pipeline = True
        self.diff_overflow = False
        self.discussions = [
            {
                "id": "d1",
                "notes": [
                    {
                        "id": 901,
                        "resolvable": True,
                        "resolved": False,
                        "body": "Secret body note Bearer should_never_appear_in_overview",
                    }
                ],
            }
        ]
        self.jobs = [
            {"id": 100, "name": "build", "stage": "build", "status": "failed", "allow_failure": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            {"id": 101, "name": "build", "stage": "build", "status": "success", "allow_failure": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
            {"id": 102, "name": "e2e", "stage": "test", "status": "failed", "allow_failure": False, "pipeline": {"id": 55}, "commit": {"id": SHA_A}},
        ]

    def __call__(self, argv: list[str], *, input=None, **kwargs) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]

        if path.endswith("/merge_requests/22") and method == "GET":
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({
                    "iid": 22,
                    "web_url": MR_URL,
                    "state": "opened",
                    "draft": False,
                    "title": "feat: ci checks",
                    "sha": self.mr_sha,
                    "source_branch": "feat/ci",
                    "target_branch": "main",
                    "diff_refs": {"base_sha": "0" * 40, "start_sha": "1" * 40, "head_sha": self.mr_sha},
                }),
                stderr="",
            )
        if path.endswith("/approvals"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"approved_by": []}), stderr="")
        if "/discussions?" in path and method == "GET":
            rows = self.discussions if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/pipelines?" in path:
            rows = [{"id": 55, "sha": self.mr_sha, "status": "failed"}] if self.has_pipeline and "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if path.endswith("/pipelines/55"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 55, "sha": self.mr_sha, "status": "failed", "web_url": "https://x/p/55"}), stderr="")
        if "/pipelines/55/jobs" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.jobs if "&page=1" in path else []), stderr="")
        if "/trigger_jobs" in path:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 404 Not Found")
        if "/bridges" in path:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
        if path.endswith("/jobs/102") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.jobs[2]), stderr="")
        if path.endswith("/jobs/102/trace") and method == "GET":
            trace = "\x1b[31mERROR\x1b[0m Bearer supersecretjwtvalue12345\nline two\n"
            return subprocess.CompletedProcess(argv, 0, stdout=trace, stderr="")
        if path.endswith("/jobs/102/retry") and method == "POST":
            retried = dict(self.jobs[2], id=199, status="pending")
            self.jobs.append(retried)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(retried), stderr="")
        if path.endswith("/jobs/199") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(next(j for j in self.jobs if j["id"] == 199)), stderr="")
        if "/versions?" in path:
            rows = [{"id": 1, "overflow": self.diff_overflow}] if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/diffs?" in path:
            rows = [{"old_path": "a.txt", "new_path": "a.txt", "collapsed": self.diff_overflow, "diff": "@@ -1,1 +1,1 @@\n-a\n+b\n"}] if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 {method} {path}")


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class CIAndEvalTests(unittest.TestCase):
    def test_overview_distinguishes_unknown_approvers_from_empty_approvals(self) -> None:
        user = {"user": {"username": "reviewer"}}
        rule = {"name": "review", "approvals_required": 1, "approved": True}
        cases = [
            *[(value, None) for value in (1, False, {}, "reviewer", None)],
            *[([user, entry], None) for entry in (None, {}, {"user": []}, {"user": {"username": 1}},
                                                  {"user": {"username": ""}})],
            ([], []), ([user], ["reviewer"]),
        ]
        for entries, expected in cases:
            with self.subTest(entries=entries), tempfile.TemporaryDirectory() as tmp:
                api = FakeCIAPI()

                def runner(argv, **kwargs):
                    if argv[-1].endswith("/approvals"):
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"approved_by": entries}), "")
                    if argv[-1].endswith("/approval_state"):
                        return subprocess.CompletedProcess(argv, 0, json.dumps({"rules": [rule]}), "")
                    return api(argv, **kwargs)

                log = Path(tmp) / "overview.jsonl"
                code, out = _cli(["overview", "--url", MR_URL, "--state-dir", tmp,
                                  "--log-file", str(log)], GitLabClient(runner=runner))
                self.assertEqual(code, 0)
                evidence = out["approval_evidence"]
                self.assertEqual(evidence["approvers"], expected)
                self.assertEqual(evidence["reason"], "approval_evidence_incomplete" if expected is None else None)
                self.assertEqual(evidence["required_rules"], [{"name": "review", "satisfied": True}])
                self.assertEqual(evidence["sha"], SHA_A)
                self.assertEqual(out["mr"]["sha"], SHA_A)
                self.assertEqual(out["pipeline"]["id"], 55)
                line, = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(json.loads(line)["exit_code"], code)

    def test_overview_handles_non_string_and_known_merge_statuses(self) -> None:
        cases = [
            *[(value, value, None, "merge_status_unknown") for value in ([], {}, None, 0, False)],
            ([], {}, None, "merge_status_changed"),
            ("mergeable", "mergeable", True, None),
            ("checking", "checking", None, "merge_status_unknown"),
            *[(value, value, False, None) for value in (
                "status_checks_must_pass", "discussions_not_resolved", "commits_status",
                "jira_association_missing", "locked_lfs_files", "merge_time", "not_open",
                "security_policy_pipeline_check", "security_policy_violations", "title_regex",
            )],
        ]
        for before, after, mergeable, reason in cases:
            with self.subTest(before=before, after=after), tempfile.TemporaryDirectory() as tmp:
                statuses = iter((before, after))
                api = FakeCIAPI()

                def runner(argv, **kwargs):
                    result = api(argv, **kwargs)
                    if argv[-1].endswith("/merge_requests/22"):
                        detail = json.loads(result.stdout)
                        detail["detailed_merge_status"] = next(statuses)
                        result.stdout = json.dumps(detail)
                    return result

                log = Path(tmp) / "overview.jsonl"
                code, out = _cli(["overview", "--url", MR_URL, "--state-dir", tmp,
                                  "--log-file", str(log)], GitLabClient(runner=runner))
                self.assertEqual(code, 0)
                self.assertEqual(out["mergeability"], {
                    "sha": SHA_A, "mergeable": mergeable, "reason": reason,
                    "block_reason": before if mergeable is False else None,
                })
                self.assertEqual(out["mr"]["sha"], SHA_A)
                self.assertEqual(out["approval_evidence"]["approvers"], [])
                self.assertEqual(out["pipeline"]["id"], 55)
                line, = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(json.loads(line)["exit_code"], code)

    def test_incomplete_discussions_preserve_stable_server_verdict(self) -> None:
        api = FakeCIAPI()
        api.discussions.append(None)

        def runner(argv, **kwargs):
            result = api(argv, **kwargs)
            if argv[-1].endswith("/merge_requests/22"):
                mr = json.loads(result.stdout)
                result.stdout = json.dumps(dict(mr, detailed_merge_status="mergeable"))
            return result

        code, out = _cli(["overview", "--url", MR_URL], GitLabClient(runner=runner))
        self.assertEqual(code, 6)
        self.assertFalse(out["discussions"]["complete"])
        self.assertIs(out["mergeability"]["mergeable"], True)

    def test_overview_unknown_status_and_moved_head_keep_legacy_fields(self) -> None:
        for final_sha, expected_exit in ((SHA_A, 0), (SHA_B, 6)):
            with self.subTest(final_sha=final_sha):
                api = FakeCIAPI()
                heads = iter((SHA_A, final_sha))

                def runner(argv, **kwargs):
                    result = api(argv, **kwargs)
                    if argv[-1].endswith("/merge_requests/22"):
                        mr = json.loads(result.stdout)
                        mr.update(sha=next(heads), detailed_merge_status="unrecognized_status")
                        result.stdout = json.dumps(mr)
                    return result

                code, out = _cli(["overview", "--url", MR_URL], GitLabClient(runner=runner))
                self.assertEqual(code, expected_exit)
                self.assertIsNone(out["mergeability"]["mergeable"])
                self.assertEqual(out["mr"]["sha"], SHA_A)
                self.assertEqual(out["mr"]["approved_by"], [])
                self.assertEqual(out["mr"]["merge_status"], "unrecognized_status")
                self.assertEqual(out["pipeline"]["id"], 55)
                self.assertIsInstance(out["failed_jobs"], list)
                if final_sha != SHA_A:
                    self.assertIsNone(out["approval_evidence"]["sha"])
                    self.assertIsNone(out["approval_evidence"]["approvers"])
                    self.assertIsNone(out["mergeability"]["sha"])
                    self.assertFalse(out["completeness"]["pinned"])

    def test_overview_uses_gitlab_status_and_handles_missing_approvals(self) -> None:
        for final_status in ("mergeable", "not_approved"):
            with self.subTest(final_status=final_status):
                api = FakeCIAPI()
                statuses = iter(("mergeable", final_status))

                def runner(argv, **kwargs):
                    path = argv[-1]
                    if path.endswith("/approvals"):
                        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 403 Forbidden")
                    result = api(argv, **kwargs)
                    if path.endswith("/merge_requests/22"):
                        mr = json.loads(result.stdout)
                        mr["detailed_merge_status"] = next(statuses)
                        result.stdout = json.dumps(mr)
                    return result

                code, out = _cli(["overview", "--url", MR_URL], GitLabClient(runner=runner))
                self.assertEqual(code, 0)
                self.assertTrue(out["discussions"]["has_unresolved"])
                self.assertIsNone(out["approval_evidence"]["approvers"])
                if final_status == "mergeable":
                    self.assertIs(out["mergeability"]["mergeable"], True)
                else:
                    self.assertIsNone(out["mergeability"]["mergeable"])
                    self.assertEqual(out["mergeability"]["reason"], "merge_status_changed")

    def test_overview_approval_rules_and_merge_blockers(self) -> None:
        api = FakeCIAPI()
        def runner(argv, **kwargs):
            path = argv[-1]
            if path.endswith('/approval_state'):
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'rules': [{'name': 'review', 'approvals_required': 1, 'approved': True}]}), stderr='')
            result = api(argv, **kwargs)
            if path.endswith('/merge_requests/22'):
                data = json.loads(result.stdout)
                data['detailed_merge_status'] = 'status_checks_must_pass'
                result.stdout = json.dumps(data)
            return result
        code, out = _cli(['overview', '--url', MR_URL], GitLabClient(runner=runner))
        self.assertEqual(code, 0)
        self.assertEqual(out['approval_evidence']['required_rules'], [{'name': 'review', 'satisfied': True}])
        self.assertEqual(out['mergeability']['block_reason'], 'status_checks_must_pass')
        self.assertEqual(out['mergeability']['sha'], SHA_A)

    def test_overview_no_pipeline_then_failed_job_log_and_retry(self) -> None:
        api = FakeCIAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--chunk-dir", str(Path(tmp) / "c"), "--log-file", str(Path(tmp) / "l.jsonl")]

            api.has_pipeline = False
            c0, o0 = _cli(["overview", "--url", MR_URL, *common], client)
            self.assertEqual(c0, 0)
            self.assertIsNone(o0["pipeline"])
            self.assertEqual(o0["discussions"]["unresolved_count"], 1)
            self.assertNotIn("should_never_appear_in_overview", json.dumps(o0))
            self.assertEqual(o0["next_actions"][0]["kind"], "overview")

            # Pipeline appears: build#100 was superseded by green build#101, so only e2e#102 fails
            api.has_pipeline = True
            c1, o1 = _cli(["overview", "--url", MR_URL, *common], client)
            self.assertEqual(c1, 0)
            self.assertEqual(o1["pipeline"]["failed_job_ids"], [102])
            self.assertNotIn("Bearer", json.dumps(o1))
            self.assertNotIn("should_never_appear_in_overview", json.dumps(o1))

            # job-log verifies SHA mismatch fails closed
            c_sha, o_sha = _cli(["job-log", "--url", MR_URL, "--job-id", "102", "--expected-sha", SHA_B, *common], client)
            self.assertEqual(c_sha, 1)
            self.assertEqual(o_sha["error"]["code"], "job_sha_mismatch")
            api.jobs[2]["id"] = 999
            code, foreign = _cli(["job-log", "--url", MR_URL, "--job-id", "102", "--attempt-summary", *common], client)
            self.assertEqual(code, 1)
            self.assertEqual(foreign["error"]["code"], "job_id_mismatch")
            self.assertNotIn("chunks", foreign)
            api.jobs[2]["id"] = 102
            api.mr_sha = api.jobs[2]["commit"]["id"] = "unknown"
            code, invalid = _cli(["job-log", "--url", MR_URL, "--job-id", "102", "--attempt-summary", *common], client)
            self.assertEqual(code, 1)
            self.assertNotIn("chunks", invalid)
            api.mr_sha = api.jobs[2]["commit"]["id"] = SHA_A
            project_args = ["--host", "gitlab.corp.internal", "--project", "org/svc",
                            "--job-id", "102", "--attempt-summary", *common]
            for entry in (["validate", "--target-command", "job-log"], ["job-log", "--plan"]):
                code, payload = _cli([*entry, *project_args], client)
                self.assertEqual((code, payload["error"]["code"]), (2, "expected_sha_required"))

            # job-log strips ANSI and redacts secrets + supports chunked read
            c2, o2 = _cli(["job-log", "--url", MR_URL, "--job-id", "102",
                           "--attempt-summary", "--op-id", "x" * 64, *common], client)
            self.assertEqual(c2, 0)
            self.assertNotIn("\x1b", o2["tail_preview"])
            self.assertNotIn("supersecretjwtvalue12345", o2["tail_preview"])
            for kind, chunks in (("job-log", o2["chunks"]), ("attempt-summary", o2["attempt_summary"]["chunks"])):
                code, page = _cli(["read-chunk", "--handle", chunks["handle"], "--chunk", "1", *common], client)
                self.assertEqual(code, 0)
                self.assertEqual(page["kind"], kind)

            # job-retry verifies new attempt 199 appeared
            c3, o3 = _cli(["job-retry", "--url", MR_URL, "--job-id", "102", *common], client)
            self.assertEqual(c3, 0)
            self.assertEqual(o3["new_job_id"], 199)
            self.assertEqual(o3["next_actions"][0]["args"]["job_id"], 199)

    def test_diff_server_overflow_returns_exit_6(self) -> None:
        api = FakeCIAPI()
        api.diff_overflow = True
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--chunk-dir", str(Path(tmp) / "c"), "--log-file", str(Path(tmp) / "l.jsonl")]
            code, out = _cli(["diff", "--url", MR_URL, *common], client)
            self.assertEqual(code, 6)
            self.assertFalse(out["completeness"]["comprehensive"])
            self.assertTrue(out["completeness"]["server_limits_hit"])

    def test_standalone_eval_runs_cleanly_and_records_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            metrics = Path(tmp) / "eval-metrics.jsonl"
            baseline = Path(tmp) / "baseline.json"
            baseline.write_text(json.dumps({"pass_rate": 1.0}), encoding="utf-8")
            code, out = _cli(["eval", "--baseline", str(baseline), "--metrics-out", str(metrics), "--log-file", str(Path(tmp) / "l.jsonl")])
            self.assertEqual(code, 0)
            self.assertTrue(out["ok"])
            self.assertEqual(out["metrics"]["pass_rate"], 1.0)
            self.assertFalse(out["baseline_comparison"]["regressed"])
            self.assertTrue(metrics.is_file())
            scenario = next(s for s in out["scenarios"] if s["name"] == "auto_merge_help_invalid_then_observe_only_plan")
            self.assertEqual(
                (scenario["passed"], scenario["cli_calls"], scenario["cli_errors"], scenario["expected_calls"], scenario["extra_actions"], scenario["error_recovery"]),
                (True, 3, 1, 3, 0, True),
            )
            saved = json.loads(metrics.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(saved["metrics"]["scenarios_passed"], len(saved["scenarios"]))

    def test_plan_mode_runs_offline_without_bridge_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl"), "--config", str(Path(tmp) / "missing.json")]
            for args in (
                ["overview", "--url", MR_URL, "--plan", *common],
                ["reply", "--url", MR_URL, "--discussion-id", "d1", "--body", "hi", "--dry-run", *common],
                ["close-mr", "--url", MR_URL, "--plan", *common],
                ["approve", "--url", CORPORATE_MR_URL, "--expected-sha", SHA_B, "--plan", *common],
            ):
                code, out = _cli(args, None)
                self.assertEqual(code, 0, msg=args)
                self.assertTrue(out["ok"])
                self.assertTrue(out["planned"])


if __name__ == "__main__":
    unittest.main()
