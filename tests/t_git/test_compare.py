"""Offline contract tests for the read-only PR/MR reconciler."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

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
                 gitlab_base=GL_BASE):
        self.github_patch = github_patch
        self.gitlab_patch = gitlab_patch
        self.with_chunks = with_chunks
        self.commits = commits or [("2" * 40, "feature"), ("4" * 40, "feature")]
        self.gitlab_head = gitlab_head
        self.gitlab_base = gitlab_base
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[0] == "gh":
            if argv[1:3] == ["pr", "view"]:
                return 0, json.dumps({
                    "url": PR_URL, "number": 11, "state": "OPEN", "isDraft": False,
                    "title": "totally unrelated title", "headRefName": "feature",
                    "headRefOid": GH_HEAD, "baseRefName": "main",
                    "baseRefOid": GH_BASE,
                    "commits": [{"oid": self.commits[0][0],
                                 "messageHeadline": self.commits[0][1]}],
                    "statusCheckRollup": [{"name": "build", "conclusion": "SUCCESS"}],
                    "mergeStateStatus": "CLEAN",
                }), ""
            if argv[1:3] == ["pr", "diff"]:
                return (0, self.github_patch, "") if self.github_patch else (1, "", "no diff")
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
                return 6, json.dumps({
                    "sha": self.gitlab_head,
                    "diff_refs": {"base_sha": self.gitlab_base,
                                  "start_sha": self.gitlab_base,
                                  "head_sha": self.gitlab_head},
                    "chunks": {"handle": "diff-x", "total_chunks": 1}
                    if self.with_chunks else {"handle": None, "total_chunks": 0},
                }), ""
            if command == "read-chunk":
                if not self.with_chunks or not self.gitlab_patch:
                    return 1, "", "no chunk"
                return 0, json.dumps({
                    "has_more": False,
                    "data": [{"old_path": "src/app.js", "new_path": "src/app.js",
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

    def run_compare(self, runner, *, repo=None):
        return compare.compare(gitlab_url=MR_URL, github_url=PR_URL,
                               mapping_file=self.mapping, runner=runner,
                               scripts_dir=ROOT / "scripts", repo=repo)

    def test_exact_head_equality(self) -> None:
        payload, code = self.run_compare(
            Runner(gitlab_head=GH_HEAD, gitlab_base=GH_BASE))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "exact")
        self.assertEqual(payload["pairing"]["matchedBy"], "configured-repository-pair")
        self.assertNotEqual(payload["github"]["titleObserved"],
                            payload["gitlab"]["titleObserved"])

    def test_patch_equivalent_after_rebase(self) -> None:
        payload, code = self.run_compare(Runner())
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["equivalence"]["verdict"], "patch-equivalent")
        self.assertTrue(payload["equivalence"]["patchEqual"])
        self.assertFalse(payload["equivalence"]["headShaEqual"])

    def test_divergent_patch_is_blocked(self) -> None:
        runner = Runner(gitlab_patch=PATCH.replace("+added", "+different"))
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


if __name__ == "__main__":
    unittest.main()
