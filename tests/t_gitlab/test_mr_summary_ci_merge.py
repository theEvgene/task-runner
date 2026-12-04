"""Offline tests for multi-MR summary, bounded post-push CI wait, and guarded merge."""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.bridge_stage import build_lenovo_argv  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402

SHA1, SHA2 = "a" * 40, "b" * 40
MERGE_SHA, SQUASH_SHA = "c" * 40, "d" * 40
URL1 = "https://gitlab.corp.internal/team/app/-/merge_requests/11"
URL2 = "https://gitlab.corp.internal/team/app/-/merge_requests/12"
KEY1 = ("team%2Fapp", "11")
KEY2 = ("team%2Fapp", "12")
MR_PATH = re.compile(r"^/projects/([^/]+)/merge_requests/(\d+)")

COMPLETE = {"comprehensive": True, "truncated": False, "server_limits_hit": False, "reasons": []}


def mr_doc(iid: int, head: str) -> dict[str, Any]:
    return {
        "iid": iid,
        "web_url": f"https://gitlab.corp.internal/team/app/-/merge_requests/{iid}",
        "title": f"feat: mr {iid}",
        "state": "opened",
        "draft": False,
        "sha": head,
        "source_branch": f"feat/{iid}",
        "target_branch": "main",
        "squash": True,
        "force_remove_source_branch": False,
        "detailed_merge_status": "mergeable",
        "has_conflicts": False,
    }


class FakeGitLab:
    def __init__(self) -> None:
        self.mrs: dict[tuple[str, str], dict[str, Any]] = {}
        self.approvals: dict[tuple[str, str], Any] = {}
        self.rules: dict[tuple[str, str], Any] = {}
        self.discussions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.pipelines: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.details: dict[int, dict[str, Any]] = {}
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.pipeline_frames: list[list[dict[str, Any]]] | None = None
        self.pipeline_calls = 0
        self.merge_calls: list[dict[str, Any]] = []
        self.merge_behavior = "ok"

    def add_mr(self, key: tuple[str, str], head: str) -> None:
        self.mrs[key] = mr_doc(int(key[1]), head)
        self.approvals[key] = {"approved_by": []}
        self.rules[key] = {"rules": []}
        self.discussions[key] = []

    def _key(self, path: str) -> tuple[tuple[str, str] | None, str]:
        match = MR_PATH.match(path)
        if not match:
            return None, ""
        return (match.group(1), match.group(2)), path[match.end():]

    def get(self, host: str, path: str) -> Any:
        bare = path.split("?")[0]
        project_pipeline = re.match(r"^/projects/[^/]+/pipelines/(\d+)$", bare)
        if project_pipeline:
            pid = int(project_pipeline.group(1))
            if pid not in self.details:
                raise TGitlabError("gitlab_not_found", f"pipeline {pid} unavailable", exit_code=1)
            return dict(self.details[pid])
        key, suffix = self._key(bare)
        if key is None:
            raise TGitlabError("gitlab_not_found", f"unhandled GET {path}", exit_code=1)
        if suffix == "":
            if key not in self.mrs:
                raise TGitlabError("mr_unavailable", f"MR {key} unavailable", exit_code=1)
            return dict(self.mrs[key])
        if suffix == "/approvals":
            if key in self.approvals:
                return self.approvals[key]
            raise TGitlabError("gitlab_not_found", "approvals unavailable", exit_code=1)
        if suffix == "/approval_state":
            if key in self.rules:
                return self.rules[key]
            raise TGitlabError("gitlab_not_found", "approval rules unavailable", exit_code=1)
        if suffix.startswith("/discussions"):
            return list(self.discussions.get(key, []))
        if suffix == "/pipelines":
            return list(self.pipelines.get(key, []))
        pipeline = re.match(r"^/pipelines/(\d+)$", suffix)
        if pipeline:
            pid = int(pipeline.group(1))
            if pid not in self.details:
                raise TGitlabError("gitlab_not_found", f"pipeline {pid} unavailable", exit_code=1)
            return dict(self.details[pid])
        raise TGitlabError("gitlab_not_found", f"unhandled GET {path}", exit_code=1)

    def paginate(self, host: str, path: str) -> dict[str, Any]:
        bare = path.split("?")[0]
        project_jobs = re.match(r"^/projects/[^/]+/pipelines/(\d+)/jobs$", bare)
        if project_jobs:
            return {"items": list(self.jobs.get(int(project_jobs.group(1)), [])), "completeness": dict(COMPLETE)}
        if bare.endswith("/trigger_jobs") or bare.endswith("/bridges"):
            return {"items": [], "completeness": dict(COMPLETE)}
        key, suffix = self._key(bare)
        if key is None:
            raise TGitlabError("gitlab_not_found", f"unhandled paginate {path}", exit_code=1)
        if suffix.startswith("/discussions"):
            return {"items": list(self.discussions.get(key, [])), "completeness": dict(COMPLETE)}
        if suffix == "/pipelines":
            if self.pipeline_frames is not None:
                index = min(self.pipeline_calls, len(self.pipeline_frames) - 1)
                rows = self.pipeline_frames[index]
                self.pipeline_calls += 1
                return {"items": list(rows), "completeness": dict(COMPLETE)}
            return {"items": list(self.pipelines.get(key, [])), "completeness": dict(COMPLETE)}
        pipeline = re.match(r"^/pipelines/(\d+)/jobs$", suffix)
        if pipeline:
            return {"items": list(self.jobs.get(int(pipeline.group(1)), [])), "completeness": dict(COMPLETE)}
        if suffix.endswith("/trigger_jobs") or suffix.endswith("/bridges"):
            return {"items": [], "completeness": dict(COMPLETE)}
        raise TGitlabError("gitlab_not_found", f"unhandled paginate {path}", exit_code=1)

    def put(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        key, suffix = self._key(path.split("?")[0])
        if key is None or suffix != "/merge":
            raise TGitlabError("gitlab_not_found", f"unhandled PUT {path}", exit_code=1)
        self.merge_calls.append(dict(body or {}))
        mr = self.mrs[key]
        if self.merge_behavior == "ok":
            mr.update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA if body and body.get("squash") else None,
            )
        return dict(mr)

    def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
        raise TGitlabError("unexpected_post", f"unexpected POST {path}", exit_code=1)

    def get_text(self, host: str, path: str) -> str:
        return ""


def run_cli(argv: list[str], client: FakeGitLab | None = None) -> tuple[int, dict[str, Any]]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = main(argv, client=client)
    return code, json.loads(buffer.getvalue().strip())


def add_success_pipeline(fake: FakeGitLab, key: tuple[str, str], head: str, pid: int = 7) -> None:
    fake.pipelines[key] = [{"id": pid, "sha": head, "status": "success"}]
    fake.details[pid] = {"id": pid, "sha": head, "status": "success", "web_url": f"https://x/p/{pid}"}
    fake.jobs[pid] = []


class SummaryTests(unittest.TestCase):
    def test_unavailable_mr_does_not_erase_other_results(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["mr-summary", "--url", URL1, "--url", URL2,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(out["results"]), 2)
        self.assertEqual(out["results"][0]["outcome"], "summarized")
        self.assertEqual(out["results"][0]["head_sha"]["observed"], SHA1)
        self.assertEqual(out["results"][0]["pipeline"]["id"], 7)
        self.assertEqual(out["results"][1]["outcome"], "unavailable")
        self.assertEqual(out["summary"]["unavailable"], 1)
        self.assertEqual(out["summary"]["summarized"], 1)

    def test_summary_reports_merge_blockers_and_required_checks(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
        fake.discussions[KEY1] = [
            {"id": "d1", "notes": [{"id": 1, "resolvable": True, "resolved": False}]}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["mr-summary", "--url", URL1, "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        result = out["results"][0]
        codes = {blocker["code"] for blocker in result["merge_blockers"]}
        self.assertIn("discussions_not_resolved", codes)
        self.assertIn("approval_rule:review", codes)
        self.assertEqual(
            result["required_checks"],
            [{"kind": "approval", "name": "review", "satisfied": False},
             {"kind": "ci", "name": "pipeline", "status": "success", "satisfied": True}],
        )


class CiWaitTests(unittest.TestCase):
    def test_terminal_failure_returns_sha_verified_evidence_actions(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.pipelines[KEY1] = [{"id": 8, "sha": SHA1, "status": "failed"}]
        fake.details[8] = {"id": 8, "sha": SHA1, "status": "failed", "web_url": "https://x/p/8"}
        fake.jobs[8] = [
            {"id": 80, "name": "e2e", "status": "failed", "commit": {"id": SHA1}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "3",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["outcome"], "failed")
        self.assertEqual(out["polls"]["used"], 1)
        self.assertEqual(out["job_diagnostics"]["failed_job_ids"], [80])
        kinds = {action["kind"] for action in out["next_actions"]}
        self.assertEqual(kinds, {"job_log", "attempt_summary"})
        for command in out["job_diagnostics"]["evidence_commands"]:
            self.assertIn(f"--expected-sha {SHA1}", command)

    def test_head_drift_stops_before_pipeline_read(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA2)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["outcome"], "head_drift")
        self.assertEqual(out["observed_head_sha"], SHA2)
        self.assertEqual(out["polls"]["used"], 1)

    def test_absence_then_success_and_pending_budget(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.pipeline_frames = [
            [],
            [{"id": 9, "sha": SHA1, "status": "success"}],
        ]
        fake.details[9] = {"id": 9, "sha": SHA1, "status": "success", "web_url": "https://x/p/9"}
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "3",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual((code, out["outcome"], out["polls"]["used"]), (0, "passed", 2))

        fake2 = FakeGitLab()
        fake2.add_mr(KEY1, SHA1)
        fake2.pipelines[KEY1] = [{"id": 10, "sha": SHA1, "status": "running"}]
        fake2.details[10] = {"id": 10, "sha": SHA1, "status": "running", "web_url": "https://x/p/10"}
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1, "--max-polls", "2",
                 "--interval-seconds", "0", "--state-dir", str(Path(tmp) / "state"),
                 "--log-file", str(Path(tmp) / "log")],
                fake2,
            )
        self.assertEqual((code, out["outcome"], out["polls"]["used"]), (3, "pending", 2))


class MergeTests(unittest.TestCase):
    def _ready(self, fake: FakeGitLab) -> None:
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.approvals[KEY1] = {"approved_by": [{"user": {"username": "reviewer"}}]}
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}

    def test_blocked_merge_never_posts_and_lists_blockers(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
        fake.discussions[KEY1] = [
            {"id": "d1", "notes": [{"id": 1, "resolvable": True, "resolved": False}]}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["verdict"], "blocked")
        codes = {blocker["code"] for blocker in out["blockers"]}
        self.assertIn("approval_rule_unsatisfied", codes)
        self.assertIn("discussions_not_resolved", codes)
        self.assertEqual(fake.merge_calls, [])

    def test_guarded_merge_pins_sha_and_verifies_resulting_sha(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--squash", "--remove-source-branch",
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["resulting_sha"], SQUASH_SHA)
        self.assertEqual(fake.merge_calls, [
            {"sha": SHA1, "squash": True, "should_remove_source_branch": True}
        ])

    def test_plan_offline_has_no_gitlab_read_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--plan",
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log"),
                 "--config", str(Path(tmp) / "missing.json")],
                None,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["planned"])
        self.assertEqual(out["controls"], {"squash": True, "remove_source_branch": False})

    def test_unknown_merge_result_is_recovered_by_same_op_readback(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        fake.merge_behavior = "leave_open"
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")]
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--op-id", "mergeop1", *common],
                fake,
            )
            self.assertEqual(code, 5)
            self.assertEqual(out["error"]["code"], "merge_mr_unconfirmed")
            fake.mrs[KEY1].update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA,
            )
            code, out = run_cli(["resume", "--op-id", "mergeop1", *common], fake)
        self.assertEqual(code, 0)
        self.assertTrue(out["reconciled"])
        self.assertEqual(out["resulting_sha"], SQUASH_SHA)


class BridgeSelectorTests(unittest.TestCase):
    CFG = {"lenovo_checkout": "C:\\repo", "lenovo_python": "python.exe"}

    def test_mr_summary_repeats_url_selector_and_carries_budget(self) -> None:
        argv, _ = build_lenovo_argv(
            "mr-summary",
            {"url": [URL1, URL2], "max_mrs": 20},
            self.CFG,
            "summaryop",
        )
        self.assertEqual(argv.count("--url"), 2)
        self.assertEqual(argv[argv.index("--max-mrs") + 1], "20")

    def test_ci_wait_carries_bounded_poll_options(self) -> None:
        argv, _ = build_lenovo_argv(
            "ci-wait",
            {"url": URL1, "expected_sha": SHA1, "max_polls": 3, "interval_seconds": 15},
            self.CFG,
            "ciwaitop",
        )
        self.assertEqual(argv[argv.index("--max-polls") + 1], "3")
        self.assertEqual(argv[argv.index("--interval-seconds") + 1], "15")

    def test_merge_mr_preserves_squash_and_branch_controls(self) -> None:
        argv, _ = build_lenovo_argv(
            "merge-mr",
            {"url": URL1, "expected_sha": SHA1, "squash": True,
             "remove_source_branch": True, "keep_source_branch": False},
            self.CFG,
            "mergeop2",
        )
        self.assertIn("--squash", argv)
        self.assertIn("--remove-source-branch", argv)
        self.assertNotIn("--no-squash", argv)


if __name__ == "__main__":
    unittest.main()
