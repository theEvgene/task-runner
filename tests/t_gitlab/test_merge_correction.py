"""Correction-round regressions: one attributed merge PUT and provider-owned policy."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_gitlab.bridge_stage import build_lenovo_argv  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402
from t_gitlab.state import StateStore, compute_op_request_digest  # noqa: E402
from gitlab_fakes import (  # noqa: E402
    FakeGitLab,
    KEY1,
    MERGE_SHA,
    SHA1,
    SHA2,
    SQUASH_SHA,
    URL1,
    add_success_pipeline,
    run_cli,
)


class MergeCorrectionTests(unittest.TestCase):
    def _ready(self, fake: FakeGitLab) -> None:
        fake.add_mr(KEY1, SHA1)
        add_success_pipeline(fake, KEY1, SHA1)
        fake.approvals[KEY1] = {"approved_by": [{"user": {"username": "reviewer"}}]}
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}

    def test_post_put_read_failure_stays_one_put_and_replays_read_only(self) -> None:
        """Red on f5e13d3: a 503 after the first PUT re-sends the same merge on replay."""
        fake = FakeGitLab()
        self._ready(fake)
        fake.merge_behavior = "leave_open"
        fake.fail_mr_get_once_after_merge = 1
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")]
            argv = ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--op-id", "mergeop-read", *common]
            code, out = run_cli(argv, fake)
            self.assertEqual(code, 5)
            self.assertEqual(out["error"]["code"], "merge_mr_unconfirmed")
            self.assertEqual(len(fake.merge_calls), 1)
            code, out = run_cli(argv, fake)
        self.assertEqual(len(fake.merge_calls), 1)
        self.assertEqual(code, 5)
        self.assertTrue(out["reconciled"])
        self.assertIsNone(out["applied"])
        self.assertEqual(out["error"]["code"], "merge_reconcile_outcome_pending")
        self.assertIn("resume --op-id mergeop-read", out["error"]["hint"])
        self.assertEqual(out["next_actions"][0]["kind"], "resume")

    def test_resume_rejects_foreign_merged_head(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        fake.merge_behavior = "leave_open"
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")]
            code, _ = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--op-id", "mergeop-foreign", *common],
                fake,
            )
            self.assertEqual(code, 5)
            # Someone else merged a different head after our unacknowledged request.
            fake.mrs[KEY1].update(
                state="merged",
                sha=SHA2,
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
            )
            code, out = run_cli(["resume", "--op-id", "mergeop-foreign", *common], fake)
        self.assertEqual(code, 5)
        self.assertIsNone(out["applied"])
        self.assertEqual(out["error"]["code"], "merge_reconcile_source_sha_mismatch")
        self.assertEqual(len(fake.merge_calls), 1)

    def test_rejected_put_does_not_claim_an_independent_same_head_merge(self) -> None:
        class RejectedMerge(FakeGitLab):
            def put(self, host, path, body=None):
                self.merge_calls.append(dict(body))
                raise TGitlabError("gitlab_api_error", "HTTP 405", details={"http_status": 405})

        fake = RejectedMerge()
        self._ready(fake)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--op-id", "merge-rejected", "--state-dir", tmp,
                      "--log-file", str(Path(tmp) / "log")]
            code, rejected = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--no-squash", *common],
                fake,
            )
            self.assertEqual(code, 5)
            self.assertIn(rejected["error"]["code"], ("merge_mr_unconfirmed", "merge_mr_rejected"))
            fake.mrs[KEY1].update(state="merged", merge_commit_sha=MERGE_SHA, squash_commit_sha=SQUASH_SHA)
            code, out = run_cli(["resume", *common], fake)
        self.assertEqual(code, 5)
        self.assertIsNone(out["applied"])
        self.assertFalse(out.get("verified"))
        self.assertEqual(len(fake.merge_calls), 1)

    def test_conflicting_approvals_and_ambiguous_notes_do_not_veto_put(self) -> None:
        for conflict in ("approvals", "discussions"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                fake = FakeGitLab()
                self._ready(fake)
                if conflict == "approvals":
                    fake.approvals[KEY1]["approvals_left"] = 1
                else:
                    fake.discussions[KEY1] = [{"id": "d", "notes": [{"id": 7, "resolved": False}]}]
                code, out = run_cli(
                    ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--state-dir", tmp,
                     "--log-file", str(Path(tmp) / "log")],
                    fake,
                )
                self.assertEqual(code, 0)
                self.assertTrue(out["verified"])
                self.assertEqual(len(fake.merge_calls), 1)

    def test_resume_rejects_independent_merge_of_blocked_operation(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA2)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")]
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1, "--op-id", "mergeop-blocked", *common],
                fake,
            )
            self.assertEqual((code, out["verdict"]), (1, "blocked"))
            self.assertEqual(fake.merge_calls, [])
            # The same head is merged independently; no PUT was ever attempted here.
            fake.mrs[KEY1].update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA,
            )
            code, out = run_cli(["resume", "--op-id", "mergeop-blocked", *common], fake)
        self.assertEqual(code, 5)
        self.assertIsNone(out["applied"])
        self.assertEqual(out["error"]["code"], "merge_reconcile_attempt_unobserved")
        self.assertEqual(fake.merge_calls, [])

    def test_staged_profile_identity_preserves_original_op_resume(self) -> None:
        """Red on f5e13d3: a Lenovo staging path rejected the identical profile bytes."""
        payload = b'schema: pipeline-observer-checks/1\n'
        digest = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dell_profile = root / "dell" / "profile.json"
            lenovo_profile = root / "lenovo" / "profile.json"
            dell_profile.parent.mkdir(parents=True)
            lenovo_profile.parent.mkdir(parents=True)
            dell_profile.write_bytes(payload)
            lenovo_profile.write_bytes(payload)
            base = {"url": URL1, "expected_sha": SHA1, "squash": True,
                    "remove_source_branch": False, "profile_sha256": digest, "plan": False}
            dell_params = {**base, "profile_file": str(dell_profile)}
            lenovo_params = {**base, "profile_file": str(lenovo_profile)}
            store = StateStore(root / "state")
            store.upsert_operation(
                "mergeprofile1",
                {
                    "command": "merge-mr",
                    "mode": "lenovo-local",
                    "params": lenovo_params,
                    "request_digest": compute_op_request_digest("merge-mr", lenovo_params),
                    "pre_write": {
                        "pre_state": "opened",
                        "pre_sha": SHA1,
                        "mutation_phase": "put_attempted",
                        "acknowledged_result_sha": SQUASH_SHA,
                    },
                    "status": "unknown",
                    "target": URL1,
                },
            )
            snapshot = root / "reconcile.json"
            snapshot.write_text(
                json.dumps({"op_id": "mergeprofile1", "command": "merge-mr",
                            "params": dell_params, "pre_write": {}}),
                encoding="utf-8",
            )
            fake = FakeGitLab()
            self._ready(fake)
            fake.mrs[KEY1].update(
                state="merged",
                merged_at="2026-12-04T10:00:00Z",
                merge_commit_sha=MERGE_SHA,
                squash_commit_sha=SQUASH_SHA,
            )
            code, out = run_cli(
                ["resume", "--op-id", "mergeprofile1", "--reconcile-file", str(snapshot),
                 "--mode", "lenovo-local", "--state-dir", str(root / "state"),
                 "--log-file", str(root / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["op_id"], "mergeprofile1")
        self.assertEqual(out["resulting_sha"], SQUASH_SHA)
        self.assertEqual(fake.merge_calls, [])

    def test_negative_approval_requirement_does_not_veto_put(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": -1, "approved": True}]}
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(len(fake.merge_calls), 1)

    def test_unreadable_discussion_notes_do_not_veto_put(self) -> None:
        fake = FakeGitLab()
        self._ready(fake)
        fake.discussions[KEY1] = [{"id": "d1", "notes": [None]}]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(len(fake.merge_calls), 1)

    def test_unavailable_approval_rules_never_read_before_explicit_merge(self) -> None:
        class MergeOnlyGitLab(FakeGitLab):
            def get(self, host, path):
                # Only the MR identity and post-merge readback may be read.
                if self._key(path)[1] != "":
                    raise AssertionError(f"Unexpected readiness GET: {path}")
                return super().get(host, path)

            def paginate(self, host, path):
                raise AssertionError(f"Unexpected readiness pagination: {path}")

        fake = MergeOnlyGitLab()
        fake.add_mr(KEY1, SHA1)
        del fake.rules[KEY1]
        del fake.approvals[KEY1]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["merge-mr", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertTrue(out["verified"])
        self.assertEqual(out["evidence"]["policy_authority"], "gitlab")
        self.assertIsNone(out["evidence"]["approvals"])
        self.assertEqual(fake.merge_calls, [
            {"sha": SHA1, "squash": True, "should_remove_source_branch": False}
        ])


class CiEvidenceCorrectionTests(unittest.TestCase):
    def test_unverified_failed_job_does_not_hide_verified_evidence(self) -> None:
        fake = FakeGitLab()
        fake.add_mr(KEY1, SHA1)
        fake.pipelines[KEY1] = [{"id": 8, "sha": SHA1, "status": "failed"}]
        fake.details[8] = {"id": 8, "sha": SHA1, "status": "failed", "web_url": "https://x/p/8"}
        fake.jobs[8] = [
            {"id": 41, "name": "unit", "status": "failed"},
            {"id": 42, "name": "e2e", "status": "failed", "commit": {"id": SHA1}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["ci-wait", "--url", URL1, "--expected-sha", SHA1,
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                fake,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out["outcome"], "failed")
        diagnostics = out["job_diagnostics"]
        self.assertEqual(diagnostics["failed_job_ids"], [41, 42])
        self.assertEqual(diagnostics["sha_verified_job_ids"], [42])
        self.assertTrue(diagnostics["verified_evidence_available"])
        self.assertEqual(len(diagnostics["evidence_commands"]), 2)
        for command in diagnostics["evidence_commands"]:
            self.assertIn("--job-id 42", command)
            self.assertNotIn("--job-id 41", command)
        self.assertEqual({action["kind"] for action in out["next_actions"]}, {"job_log", "attempt_summary"})


class BridgeCorrectionTests(unittest.TestCase):
    CFG = {"lenovo_checkout": "C:\\repo", "lenovo_python": "python.exe"}

    def test_validate_and_signed_worker_preserve_no_squash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out = run_cli(
                ["validate", "--target-command", "merge-mr", "--url", URL1,
                 "--expected-sha", SHA1, "--no-squash",
                 "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")],
                None,
            )
            self.assertEqual(code, 0)
            replay = out["next_actions"][0]["command"]
            self.assertIn("--no-squash", replay)
            self.assertNotIn("--squash", replay)

            argv, _ = build_lenovo_argv("merge-mr", out["validated_params"], self.CFG, "mergevalidate")
            self.assertIn("--no-squash", argv)
            self.assertNotIn("--squash", argv)

            fake = FakeGitLab()
            fake.add_mr(KEY1, SHA1)
            add_success_pipeline(fake, KEY1, SHA1)
            fake.approvals[KEY1] = {"approved_by": [{"user": {"username": "reviewer"}}]}
            fake.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}
            code, _ = run_cli(
                argv[4:] + ["--state-dir", str(Path(tmp) / "worker-state"),
                            "--log-file", str(Path(tmp) / "worker-log")],
                fake,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.merge_calls), 1)
        self.assertIs(fake.merge_calls[0]["squash"], False)
        self.assertEqual(fake.merge_calls[0]["sha"], SHA1)


if __name__ == "__main__":
    unittest.main()
