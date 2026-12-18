"""Offline regressions for review correction batch 2 (mirror-pr items 6-9, 11)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for extra in (ROOT / "scripts", Path(__file__).resolve().parent):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from t_git.errors import EXIT_CONFLICT, EXIT_UNKNOWN, TGitError  # noqa: E402
from t_git.mirror_pr import run_mirror_pr  # noqa: E402

from mirror_pr_fixture import FakeAdapter, RepoFixture  # noqa: E402
from test_mirror_pr_adapter_support import (  # noqa: E402
    MR_URL, AdapterFixture, FakeProviderRunner,
)

OTHER_MR_URL = "https://gitlab.example/group/app/-/merge_requests/99"


class HarnessAdapter(FakeAdapter):
    """Fixture adapter with explicit hooks at write and readback boundaries."""

    def __init__(self, fixture: RepoFixture) -> None:
        super().__init__(fixture)
        self.after_draft_write = None
        self.fail_find_after_write = False

    def find_gitlab_mr(self, source_branch: str, target_branch: str):
        if self.fail_find_after_write:
            self.fail_find_after_write = False
            raise TGitError(
                "mirror-pr-mr-identity-mismatch",
                "GitLab MR target branch does not match the operation",
                exit_code=EXIT_CONFLICT,
                details={"field": "target_branch"},
            )
        return super().find_gitlab_mr(source_branch, target_branch)

    def set_gitlab_mr_draft(self, url: str, *, draft: bool) -> None:
        super().set_gitlab_mr_draft(url, draft=draft)
        callback = self.after_draft_write
        self.after_draft_write = None
        if callback is not None:
            callback(self, url, draft)


class FreshDraftAdapter(FakeAdapter):
    """Simulates the production fresh-draft drift refusal at the adapter edge."""

    def __init__(self, fixture: RepoFixture) -> None:
        super().__init__(fixture)
        self.fresh_draft: bool | None = None

    def observe_mirror(self, pr: dict, mr: dict, *, plan: dict) -> dict:
        if self.fresh_draft is not None and mr.get("draft") is not self.fresh_draft:
            raise TGitError(
                "mirror-pr-mr-identity-mismatch",
                "GitLab MR draft state changed since lookup",
                exit_code=EXIT_CONFLICT,
                details={"expected_draft": mr.get("draft"),
                         "observed_draft": self.fresh_draft},
            )
        return super().observe_mirror(pr, mr, plan=plan)


class ProductionObserveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def production(self, name: str):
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
        adapter = adapter_fixture.adapter(
            runner, repo=str(git_fixture.repo), gitlab_mr_url=MR_URL)
        return adapter, runner, git_fixture

    def observe(self, adapter, runner, git_fixture, mr: dict):
        pr = {"source_branch": "feature/topic", "target_branch": "master"}
        plan = {"workspace": str(git_fixture.repo)}
        return adapter.observe_mirror(pr, mr, plan=plan)

    def test_fresh_github_closed_or_retargeted_pr_is_refused(self):
        cases = (
            ("closed", "github_pr_state", "CLOSED",
             "mirror-pr-pr-not-open"),
            ("source-retarget", "github_source_ref", "feature/other",
             "mirror-pr-pr-identity-mismatch"),
            ("target-retarget", "github_target_ref", "develop",
             "mirror-pr-pr-identity-mismatch"),
        )
        for label, attr, value, code in cases:
            with self.subTest(label=label):
                adapter, runner, git_fixture = self.production(label)
                mr = adapter.find_gitlab_mr("feature/topic", "master")
                self.assertIsNotNone(mr)
                gitlab_calls = len(runner.gitlab_commands())
                setattr(runner, attr, value)
                with self.assertRaises(TGitError) as caught:
                    self.observe(adapter, runner, git_fixture, mr)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
                self.assertEqual(runner.set_draft_calls, 0)
                self.assertEqual(len(runner.gitlab_commands()), gitlab_calls)

    def test_production_overview_requires_completeness_and_valid_pipeline(self):
        cases = (
            ("missing-completeness",
             lambda payload: payload.pop("completeness"),
             "overview-incomplete"),
            ("missing-pipeline",
             lambda payload: payload.pop("pipeline"),
             "pipeline-evidence-missing"),
            ("malformed-pipeline",
             lambda payload: payload.update(pipeline="success"),
             "pipeline-evidence-invalid"),
        )
        for label, mutate, reason in cases:
            with self.subTest(label=label):
                adapter, runner, git_fixture = self.production(label)
                runner.overview_hook = lambda payload, call, fn=mutate: fn(payload)
                mr = adapter.find_gitlab_mr("feature/topic", "master")
                observed = self.observe(adapter, runner, git_fixture, mr)
                ci = observed["gitlab"]["ci"]
                self.assertEqual(ci["state"], "incomplete")
                self.assertEqual(ci["reason"], reason)
                if label == "missing-completeness":
                    self.assertFalse(ci["complete"])
                    self.assertFalse(ci["pinned"])

        adapter, runner, git_fixture = self.production("verified-none")
        runner.overview_hook = lambda payload, call: payload.update(pipeline=None)
        mr = adapter.find_gitlab_mr("feature/topic", "master")
        observed = self.observe(adapter, runner, git_fixture, mr)
        ci = observed["gitlab"]["ci"]
        self.assertEqual(ci["state"], "none")
        self.assertTrue(ci["complete"])
        self.assertTrue(ci["pinned"])

    def test_post_write_readback_production_identity_error_is_wrapped(self):
        from types import SimpleNamespace

        from t_git.mirror_pr_transition import _postcheck_transition

        root = self.root / "production-readback"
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
        adapter = adapter_fixture.adapter(
            runner, repo=str(git_fixture.repo), gitlab_mr_url=MR_URL)
        self.assertIsNotNone(adapter.find_gitlab_mr("feature/topic", "master"))
        runner.target_branch = "other"
        ctx = SimpleNamespace(base_branch="master", checks={})
        with self.assertRaises(TGitError) as caught:
            _postcheck_transition(
                ctx, adapter, expected_url=MR_URL,
                source_branch="feature/topic", expected_head=runner.head,
                github_master=runner.base, expected_draft=False,
                transition="ready")
        self.assertEqual(caught.exception.code, "mirror-pr-write-unverified")
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN)
        self.assertEqual(caught.exception.details["cause"],
                         "mirror-pr-mr-identity-mismatch")
        self.assertEqual(
            caught.exception.details["cause_details"],
            {"expected": "master", "observed": "other"})

    def test_fresh_gitlab_draft_flip_against_lookup_is_refused(self):
        for lookup_draft, fresh_draft in ((True, False), (False, True)):
            with self.subTest(lookup=lookup_draft, fresh=fresh_draft):
                adapter, runner, git_fixture = self.production(
                    f"draft-{lookup_draft}-{fresh_draft}")
                runner.draft = lookup_draft
                mr = adapter.find_gitlab_mr("feature/topic", "master")
                self.assertIs(mr["draft"], lookup_draft)
                runner.draft = fresh_draft
                with self.assertRaises(TGitError) as caught:
                    self.observe(adapter, runner, git_fixture, mr)
                self.assertEqual(caught.exception.code,
                                 "mirror-pr-mr-identity-mismatch")
                self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
                self.assertEqual(caught.exception.details["expected_draft"],
                                 lookup_draft)
                self.assertEqual(caught.exception.details["observed_draft"],
                                 fresh_draft)
                self.assertEqual(runner.set_draft_calls, 0)


class OrchestratorCorrectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self, name: str):
        root = self.root / name
        root.mkdir(parents=True)
        fixture = RepoFixture(root)
        return fixture, root / "state"

    def run_pr(self, adapter: FakeAdapter, state_dir: Path, *, mode: str,
               op_id: str = "mirror-fix"):
        return run_mirror_pr(adapter, op_id=op_id, mode=mode, squash=False,
                             state_dir=state_dir)

    def existing_mr(self, fixture: RepoFixture, *, draft: bool,
                    url: str = MR_URL) -> dict:
        return {
            "url": url, "draft": draft, "title": "Existing",
            "source_branch": "feature/topic", "target_branch": "master",
            "head_sha": fixture.old_head, "base_sha": fixture.new_base,
        }

    def test_flipped_fresh_draft_blocks_default_draft_result(self):
        fixture, state_dir = self.case("flip-default")
        adapter = FreshDraftAdapter(fixture)
        adapter.mr = self.existing_mr(fixture, draft=True)
        adapter.fresh_draft = False
        result, code = self.run_pr(adapter, state_dir, mode="draft")
        self.assertEqual(code, EXIT_CONFLICT, result)
        self.assertFalse(result["ok"])
        self.assertNotEqual(result["outcome"], "mirrored")
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-mr-identity-mismatch")
        self.assertEqual(adapter.counts["set_draft"], 0)

    def test_flipped_fresh_draft_blocks_false_draft_only_receipt(self):
        fixture, state_dir = self.case("flip-blocked")
        adapter = FreshDraftAdapter(fixture)
        adapter.mr = self.existing_mr(fixture, draft=True)
        adapter.fresh_draft = False
        adapter.gitlab_ci = {"state": "running"}
        adapter.github_ci = {"state": "none"}
        result, code = self.run_pr(adapter, state_dir, mode="ready-if-clean")
        self.assertEqual(code, EXIT_CONFLICT, result)
        self.assertFalse(result["ok"])
        self.assertNotEqual(result["outcome"], "draft_only")
        self.assertNotIn("ready_blocked", result)
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-mr-identity-mismatch")
        self.assertEqual(adapter.counts["set_draft"], 0)

    def test_post_write_readback_failure_is_write_unverified_with_cause(self):
        fixture, state_dir = self.case("post-write-cause")
        adapter = HarnessAdapter(fixture)
        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        adapter.github_ci = {"state": "none"}

        def fail_readback(active: HarnessAdapter, _url: str, _draft: bool) -> None:
            active.fail_find_after_write = True

        adapter.after_draft_write = fail_readback
        result, code = self.run_pr(adapter, state_dir, mode="ready-if-clean")
        self.assertEqual(code, EXIT_UNKNOWN, result)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-write-unverified")
        self.assertEqual(result["error"]["details"]["cause"],
                         "mirror-pr-mr-identity-mismatch")
        self.assertEqual(
            result["error"]["details"]["cause_details"],
            {"field": "target_branch"})
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertEqual(result["steps"]["ready"]["attempted"], True)
        self.assertEqual(result["steps"]["ready"]["verified"], False)

    def test_pending_ready_changed_iid_stays_unknown_without_write(self):
        fixture, state_dir = self.case("changed-iid")
        adapter = HarnessAdapter(fixture)
        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        adapter.github_ci = {"state": "none"}

        def lose_ready_response(active: HarnessAdapter, _url: str,
                                _draft: bool) -> None:
            raise RuntimeError("lost Ready response")

        adapter.after_draft_write = lose_ready_response
        first, code = self.run_pr(adapter, state_dir, mode="ready-if-clean")
        self.assertEqual(code, EXIT_UNKNOWN, first)
        self.assertEqual(first["outcome"], "unknown")
        attempted_url = first["steps"]["ready"]["mr_url"]
        self.assertEqual(attempted_url, adapter.mr["url"])
        self.assertEqual(first["steps"]["ready"]["draft"], False)
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertFalse(adapter.mr["draft"])

        changed = dict(adapter.mr)
        changed["url"] = OTHER_MR_URL
        adapter.mr = changed
        second, code = self.run_pr(adapter, state_dir, mode="ready-if-clean")
        self.assertEqual(code, EXIT_UNKNOWN, second)
        self.assertFalse(second["ok"])
        self.assertEqual(second["outcome"], "unknown")
        self.assertEqual(second["error"]["code"], "mirror-pr-write-unknown")
        self.assertIn("url", second["error"]["details"]["mismatches"])
        self.assertEqual(second["error"]["details"]["attempted_url"],
                         attempted_url)
        self.assertEqual(second["steps"]["ready"]["mr_url"], attempted_url)
        self.assertEqual(second["steps"]["ready"]["attempted"], True)
        self.assertEqual(second["steps"]["ready"]["verified"], False)
        self.assertEqual(adapter.counts["set_draft"], 1)

    def test_draft_resume_settles_pending_transition_without_second_write(self):
        fixture, state_dir = self.case("draft-resume")
        adapter = HarnessAdapter(fixture)
        adapter.gitlab_ci = {"state": "success", "complete": True, "pinned": True}
        adapter.github_ci = {"state": "none"}

        def existing_ready(active: HarnessAdapter) -> None:
            plan = active.plans[-1]
            active.mr = {
                "url": MR_URL, "draft": False, "title": "Existing",
                "source_branch": "feature/topic", "target_branch": "master",
                "head_sha": plan["new_head_sha"],
                "base_sha": plan["new_base_sha"],
            }

        def lose_draft_response(active: HarnessAdapter, _url: str,
                                _draft: bool) -> None:
            raise RuntimeError("lost Draft response")

        adapter.after_prepare = existing_ready
        adapter.after_draft_write = lose_draft_response
        first, code = self.run_pr(adapter, state_dir, mode="draft")
        self.assertEqual(code, EXIT_UNKNOWN, first)
        self.assertEqual(first["outcome"], "unknown")
        self.assertEqual(first["steps"]["ready"]["draft"], True)
        self.assertEqual(first["steps"]["ready"]["attempted"], True)
        self.assertEqual(first["steps"]["ready"]["verified"], False)
        self.assertEqual(adapter.counts["set_draft"], 1)
        self.assertTrue(adapter.mr["draft"])

        second, code = self.run_pr(adapter, state_dir, mode="draft")
        self.assertEqual(code, 0, second)
        self.assertTrue(second["ok"])
        self.assertEqual(second["outcome"], "mirrored")
        self.assertTrue(second["resumed"])
        self.assertTrue(second["draft"])
        self.assertEqual(second["mr"]["url"], MR_URL)
        self.assertEqual(second["steps"]["ready"]["attempted"], True)
        self.assertEqual(second["steps"]["ready"]["verified"], True)
        self.assertEqual(second["steps"]["ready"]["observed_draft"], True)
        self.assertEqual(adapter.counts["set_draft"], 1)


if __name__ == "__main__":
    unittest.main()
