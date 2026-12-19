"""Offline CI pipeline pinning and pre-Ready recheck regressions for mirror-pr."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.mirror_pr import run_mirror_pr  # noqa: E402
from t_git.readers_gitlab import gitlab_ci_from_overview  # noqa: E402

from mirror_pr_fixture import FakeAdapter, RepoFixture  # noqa: E402
from test_mirror_pr_adapter_support import (  # noqa: E402
    MR_URL,
    AdapterFixture,
    FakeProviderRunner,
)


class PipelineRaceAdapter(FakeAdapter):
    """Returns a clean first observation, then a failed latest pipeline."""

    def __init__(self, fixture: RepoFixture) -> None:
        super().__init__(fixture)
        self.pipeline_reads = 0

    def observe_mirror(self, pr: dict, mr: dict, *, plan: dict) -> dict:
        observed = super().observe_mirror(pr, mr, plan=plan)
        self.pipeline_reads += 1
        head = plan["new_head_sha"]
        if self.pipeline_reads == 1:
            observed["gitlab"]["ci"] = {
                "state": "success", "pipelineId": 1, "sha": head,
                "complete": True, "pinned": True, "failedJobIds": [],
            }
        else:
            observed["gitlab"]["ci"] = {
                "state": "failed", "pipelineId": 2, "sha": head,
                "complete": True, "pinned": True, "failedJobIds": [20],
            }
        return observed


class AdapterPipelineObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def observe(self, name: str, hook):
        root = self.root / name
        (root / "git-fixture").mkdir(parents=True)
        (root / "fixture").mkdir()
        git_fixture = RepoFixture(root / "git-fixture")
        adapter_fixture = AdapterFixture(root / "fixture")
        runner = FakeProviderRunner(adapter_fixture)
        runner.head = git_fixture.old_head
        runner.base = git_fixture.old_base
        runner.start = git_fixture.old_base
        runner.github_head = git_fixture.old_head
        runner.github_base = git_fixture.old_base
        runner.overview_hook = hook
        adapter = adapter_fixture.adapter(
            runner, repo=str(git_fixture.repo), gitlab_mr_url=MR_URL)
        pr = {"source_branch": "feature/topic", "target_branch": "master"}
        mr = {"url": MR_URL, "draft": True}
        plan = {"workspace": str(git_fixture.repo)}
        return adapter.observe_mirror(pr, mr, plan=plan), runner

    def test_uses_latest_pipeline_for_same_head_sha(self):
        def hook(payload: dict, call: int) -> None:
            payload["pipeline"] = {
                "id": 1 if call == 1 else 2,
                "sha": payload["mr"]["sha"],
                "status": "success" if call == 1 else "failed",
                "failed_job_ids": [] if call == 1 else [20],
            }

        observed, runner = self.observe("latest", hook)
        ci = observed["gitlab"]["ci"]
        self.assertEqual(ci["state"], "failed")
        self.assertEqual(ci["pipelineId"], 2)
        self.assertEqual(ci["failedJobIds"], [20])
        self.assertEqual(ci["sha"], runner.head)
        self.assertTrue(ci["pinned"])

    def test_incomplete_overview_pipeline_evidence_blocks_ready(self):
        def hook(payload: dict, call: int) -> None:
            payload["ok"] = False
            payload["completeness"] = {
                "comprehensive": False, "pinned": True,
                "reasons": ["pipeline:identity_or_sha_unverified"],
            }
            payload["pipeline"] = {
                "id": 1, "sha": payload["mr"]["sha"], "status": "success",
            }

        observed, _ = self.observe("incomplete", hook)
        ci = observed["gitlab"]["ci"]
        self.assertEqual(ci["state"], "incomplete")
        self.assertFalse(ci["complete"])
        self.assertEqual(ci["reason"], "overview-incomplete")

    def test_ci_helper_blocks_incomplete_exit_and_unpinned_pipeline(self):
        head = "a" * 40
        complete = {
            "comprehensive": True, "pinned": True,
            "reasons": [],
        }
        exit_six = gitlab_ci_from_overview(
            {"ok": True, "mr": {"sha": head},
             "completeness": complete,
             "pipeline": {"id": 1, "sha": head, "status": "success"}},
            head, exit_code=6)
        self.assertEqual(exit_six["state"], "incomplete")
        stale = gitlab_ci_from_overview(
            {"ok": True, "completeness": complete,
             "pipeline": {"id": 1, "sha": "b" * 40, "status": "success"}},
            head)
        self.assertEqual(stale["state"], "stale")
        missing_sha = gitlab_ci_from_overview(
            {"ok": True, "completeness": complete,
             "pipeline": {"id": 1, "status": "success"}}, head)
        self.assertEqual(missing_sha["state"], "unpinned")

    def test_ci_helper_requires_explicit_completeness_and_pipeline_evidence(self):
        head = "a" * 40
        pipeline = {"id": 1, "sha": head, "status": "success"}
        complete = {"comprehensive": True, "pinned": True, "reasons": []}
        missing_cases = (
            ("completeness-missing",
             {"ok": True, "mr": {"sha": head}, "pipeline": pipeline}),
            ("completeness-empty",
             {"ok": True, "completeness": {}, "pipeline": pipeline}),
            ("comprehensive-missing",
             {"ok": True, "completeness": {"pinned": True},
              "pipeline": pipeline}),
            ("pinned-missing",
             {"ok": True, "completeness": {"comprehensive": True},
              "pipeline": pipeline}),
            ("pipeline-key-missing",
             {"ok": True, "completeness": complete}),
            ("pipeline-string",
             {"ok": True, "completeness": complete, "pipeline": "success"}),
            ("pipeline-list",
             {"ok": True, "completeness": complete, "pipeline": []}),
        )
        for label, overview in missing_cases:
            with self.subTest(label=label):
                ci = gitlab_ci_from_overview(overview, head)
                self.assertEqual(ci["state"], "incomplete")
        unpinned = gitlab_ci_from_overview(
            {"ok": True, "completeness": {"comprehensive": True, "pinned": False},
             "pipeline": pipeline}, head)
        self.assertEqual(unpinned["state"], "incomplete")
        self.assertEqual(unpinned["reason"], "overview-unpinned")
        verified_none = gitlab_ci_from_overview(
            {"ok": True, "completeness": complete, "pipeline": None}, head)
        self.assertEqual(verified_none["state"], "none")
        self.assertTrue(verified_none["complete"])
        self.assertTrue(verified_none["pinned"])
        clean = gitlab_ci_from_overview(
            {"ok": True, "completeness": complete, "pipeline": pipeline}, head)
        self.assertEqual(clean["state"], "success")
        self.assertTrue(clean["complete"])
        self.assertTrue(clean["pinned"])


class ReadyRecheckPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_pr(self, adapter: FakeAdapter, state_dir: Path):
        return run_mirror_pr(
            adapter, op_id="mirror-pipeline-recheck", mode="ready-if-clean",
            squash=False, state_dir=state_dir)

    def test_success_pipeline_then_failed_same_sha_never_writes_ready(self):
        case_root = self.root / "pipeline-race"
        case_root.mkdir(parents=True)
        fixture = RepoFixture(case_root)
        adapter = PipelineRaceAdapter(fixture)
        adapter.github_ci = {"state": "none"}
        result, code = self.run_pr(adapter, self.root / "state")
        self.assertEqual(code, 1, result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "draft_only")
        self.assertTrue(result["ready_blocked"])
        self.assertEqual(adapter.counts["set_draft"], 0)
        self.assertEqual(adapter.set_drafts, [])
        self.assertTrue(adapter.mr["draft"])
        self.assertIn("gitlab-pipeline-failed",
                      result["checks"]["ready_gate"]["blockers"])
        self.assertNotIn("ready", result["steps"])

    def test_incomplete_ci_evidence_blocks_ready_without_write(self):
        case_root = self.root / "incomplete"
        case_root.mkdir(parents=True)
        for label, ci in (
            ("explicit-false", {
                "state": "success", "pipelineId": 1, "complete": False,
                "pinned": False,
            }),
            ("missing-completeness", {"state": "success"}),
            ("missing-pinned", {"state": "success", "complete": True}),
        ):
            with self.subTest(label=label):
                label_root = case_root / label
                label_root.mkdir()
                fixture = RepoFixture(label_root)
                adapter = FakeAdapter(fixture)
                adapter.github_ci = {"state": "none"}
                adapter.gitlab_ci = ci
                state_dir = self.root / ("state-" + label)
                result, code = self.run_pr(adapter, state_dir)
                self.assertEqual(code, 1, result)
                self.assertEqual(result["outcome"], "draft_only")
                self.assertEqual(adapter.counts["set_draft"], 0)
                self.assertTrue(adapter.mr["draft"])
                self.assertIn("gitlab-pipeline-incomplete",
                              result["checks"]["ready_gate"]["blockers"])

    def test_verified_absent_pipeline_allows_ready(self):
        case_root = self.root / "verified-none"
        case_root.mkdir(parents=True)
        fixture = RepoFixture(case_root)
        adapter = FakeAdapter(fixture)
        adapter.github_ci = {"state": "none"}
        adapter.gitlab_ci = {
            "state": "none", "pipelineId": None, "sha": None,
            "complete": True, "pinned": True, "failedJobIds": [],
        }
        result, code = self.run_pr(adapter, self.root / "state-none")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ready_applied"])
        self.assertEqual(adapter.counts["set_draft"], 1)


if __name__ == "__main__":
    unittest.main()
