"""Offline contract tests for the read-only PR/MR reconciler."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import compare
from t_git.errors import TGitError

GH_BASE = "1" * 40
GH_HEAD = "2" * 40
GL_BASE = "3" * 40
GL_HEAD = "4" * 40
PR_URL = "https://github.example/owner/app/pull/11"
MR_URL = "https://gitlab.example/group/app/-/merge_requests/22"
MAPPING = {
    "version": "mirror-mapping/1",
    "mirrors": {"gitlab.example/group/app": "owner/app"},
}

PATCH = """@@ -1,3 +1,4 @@
 one
+added
 two
 three
"""

GITHUB_PATCH = f"""diff --git a/src/app.js b/src/app.js
index 1111111..2222222 100644
--- a/src/app.js
+++ b/src/app.js
{PATCH}"""


class Runner:
    def __init__(self, *, github_patch=GITHUB_PATCH, gitlab_patch=PATCH,
                 with_chunks=True, commits=None, gitlab_head=GL_HEAD,
                 gitlab_base=GL_BASE, complete=True, diff_exit=None,
                 head_drift=False, returned_pr=None, visibility="private",
                 repo_host=None, checks=None):
        self.github_patch = github_patch
        self.gitlab_patch = gitlab_patch
        self.with_chunks = with_chunks
        self.commits = commits or [("2" * 40, "feature"), ("4" * 40, "feature")]
        self.gitlab_head = gitlab_head
        self.gitlab_base = gitlab_base
        self.complete = complete
        self.diff_exit = diff_exit
        self.head_drift = head_drift
        self.returned_pr = returned_pr
        self.visibility = visibility
        self.repo_host = repo_host
        self.checks = checks if checks is not None else [
            {"name": "build", "status": "COMPLETED", "conclusion": "SUCCESS"}]
        self.calls: list[list[str]] = []
        self.views = 0

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[0] == "gh":
            if argv[1:3] == ["pr", "view"]:
                self.views += 1
                head = GH_HEAD
                if self.head_drift and self.views > 1:
                    head = "9" * 40
                return 0, json.dumps({
                    "url": self.returned_pr or PR_URL, "number": 11,
                    "state": "OPEN", "isDraft": False,
                    "title": "totally unrelated title", "headRefName": "feature",
                    "headRefOid": head, "baseRefName": "main",
                    "baseRefOid": GH_BASE,
                    "commits": [{"oid": self.commits[0][0],
                                 "messageHeadline": self.commits[0][1]}],
                    "statusCheckRollup": self.checks,
                    "mergeStateStatus": "CLEAN",
                }), ""
            if argv[1:3] == ["pr", "diff"]:
                return ((0, self.github_patch, "") if self.github_patch
                        else (1, "", "no diff"))
            if argv[1:3] == ["repo", "view"]:
                host = self.repo_host or urlsplit(self.returned_pr or PR_URL).hostname
                return 0, json.dumps({
                    "url": f"https://{host}/owner/app",
                    "visibility": self.visibility,
                    "nameWithOwner": "owner/app",
                }), ""
        if any(str(item).endswith("t-gitlab.py") for item in argv):
            command = argv[2]
            if command == "overview":
                return 0, json.dumps({"mr": {
                    "iid": 22, "title": "another title", "state": "opened",
                    "draft": False, "sha": self.gitlab_head,
                    "source_branch": "feature",
                    "target_branch": "main"}, "pipeline": {
                    "id": 5, "sha": self.gitlab_head, "status": "success",
                    "failed_job_ids": []}}), ""
            if command == "diff":
                exit_code = self.diff_exit
                if exit_code is None:
                    exit_code = 0 if self.complete else 6
                return exit_code, json.dumps({
                    "sha": self.gitlab_head,
                    "diff_refs": {"base_sha": self.gitlab_base,
                                  "start_sha": self.gitlab_base,
                                  "head_sha": self.gitlab_head},
                    "completeness": {"comprehensive": self.complete,
                                     "pinned": self.complete},
                    "chunks": {"handle": "diff-x", "total_chunks": 1}
                    if self.with_chunks else {"handle": None, "total_chunks": 0},
                }), ""
            if command == "read-chunk":
                if not self.with_chunks or not self.gitlab_patch:
                    return 1, "", "no chunk"
                return 0, json.dumps({
                    "has_more": False,
                    "data": [{"old_path": "src/app.js", "new_path": "src/app.js",
                              "a_mode": "100644", "b_mode": "100644",
                              "diff": self.gitlab_patch}],
                }), ""
        if argv[0] == "git":
            if "rev-list" in argv:
                return 0, self.commits[1][0] + "\n", ""
            if "log" in argv:
                return 0, self.commits[1][1] + "\n", ""
        return 1, "", "unexpected"


class CompareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mapping = Path(self.tmp.name) / "mapping.json"
        self.mapping.write_text(json.dumps(MAPPING), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_compare(self, runner, *, repo=None, github_url=PR_URL):
        return compare.compare(gitlab_url=MR_URL, github_url=github_url,
                               mapping_file=self.mapping, runner=runner,
                               scripts_dir=ROOT / "scripts", repo=repo)

    def test_exact_head_equality(self) -> None:
        payload, code = self.run_compare(
            Runner(gitlab_head=GH_HEAD, gitlab_base=GH_BASE))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "exact")
        self.assertEqual(payload["pairing"]["matchedBy"], "configured-repository-pair")
        self.assertEqual(payload["pairing"]["githubRepository"]["visibility"], "private")
        self.assertNotEqual(payload["github"]["titleObserved"],
                            payload["gitlab"]["titleObserved"])

    def test_patch_equivalent_after_rebase(self) -> None:
        payload, code = self.run_compare(Runner())
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "patch-equivalent")
        self.assertTrue(payload["equivalence"]["patchEqual"])
        self.assertFalse(payload["equivalence"]["headShaEqual"])

    def test_incomplete_or_unpinned_diff_is_unavailable(self) -> None:
        payload, code = self.run_compare(Runner(complete=False))
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "unavailable")
        self.assertIn("incomplete", payload["equivalence"]["reason"])

    def test_github_head_drift_is_unavailable(self) -> None:
        payload, code = self.run_compare(Runner(head_drift=True))
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "unavailable")
        self.assertIn("github", payload["equivalence"]["reason"])

    def test_divergent_patch_is_blocked(self) -> None:
        runner = Runner(gitlab_patch=PATCH.replace("+added", "+different"))
        payload, code = self.run_compare(runner)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "divergent")

    def test_trailing_space_is_significant(self) -> None:
        runner = Runner(gitlab_patch=PATCH.replace("+added", "+added "))
        payload, code = self.run_compare(runner)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "divergent")

    def test_unavailable_patch_evidence_is_unknown(self) -> None:
        runner = Runner(github_patch="", with_chunks=False)
        payload, code = self.run_compare(runner)
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "unavailable")

    def test_commit_order_uses_local_git_evidence(self) -> None:
        payload, code = self.run_compare(Runner(), repo=Path(self.tmp.name))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["commits"]["gitlab"]["evidence"], "local-git")
        self.assertEqual(payload["commits"]["gitlab"]["count"], 1)
        self.assertIsNotNone(payload["commits"]["subjectOrderEqual"])

    def test_repository_pairing_is_enforced(self) -> None:
        self.mapping.write_text(json.dumps({
            "version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/group/app": "someone/else"},
        }), encoding="utf-8")
        with self.assertRaises(TGitError) as caught:
            self.run_compare(Runner())
        self.assertEqual(caught.exception.code, "pairing-mismatch")
        self.assertEqual(caught.exception.exit_code, 1)

    def test_unmapped_repository_refuses(self) -> None:
        self.mapping.write_text(json.dumps({
            "version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/other/project": "owner/app"},
        }), encoding="utf-8")
        with self.assertRaises(TGitError) as caught:
            self.run_compare(Runner())
        self.assertEqual(caught.exception.code, "pairing-mapping-missing")

    def test_other_host_or_returned_url_is_refused(self) -> None:
        other = PR_URL.replace("github.example", "other.example")
        with self.assertRaises(TGitError) as caught:
            self.run_compare(Runner(), github_url=other)
        self.assertIn(caught.exception.code,
                      ("github-pr-mismatch", "github-repo-mismatch"))
        with self.assertRaises(TGitError) as caught:
            self.run_compare(Runner(returned_pr=PR_URL.replace("/11", "/12")))
        self.assertEqual(caught.exception.code, "github-pr-mismatch")

    def test_both_empty_patches_are_unavailable(self) -> None:
        payload, code = self.run_compare(Runner(github_patch="",
                                                gitlab_patch=""))
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "unavailable")

    def test_non_private_mirror_is_refused(self) -> None:
        with self.assertRaises(TGitError) as caught:
            self.run_compare(Runner(visibility="public"))
        self.assertEqual(caught.exception.code, "pairing-not-private")

    def test_completed_success_check_reports_success(self) -> None:
        payload, code = self.run_compare(Runner())
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["github"]["ci"]["state"], "success")


if __name__ == "__main__":
    unittest.main()
