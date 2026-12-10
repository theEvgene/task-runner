"""Exact leases for a verified rewritten-history publication on Lenovo."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "dell_lan"))
from dell_lan_common import Stop
from lenovo_remote import branch_preflight, push, remote_head


class RewriteLeaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def git(self, cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args],
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def setUp_repo(self):
        self.git(self.root, "init", "--quiet", "--bare", "remote.git")
        self.git(self.root, "init", "--quiet", "work")
        work = self.root / "work"
        self.git(work, "config", "user.email", "test@example.invalid")
        self.git(work, "config", "user.name", "Test")
        self.git(work, "remote", "add", "origin", str(self.root / "remote.git"))
        self.work = work
        return work

    def commit(self, name):
        (self.work / "file").write_text(name, encoding="utf-8")
        self.git(self.work, "add", "file")
        self.git(self.work, "commit", "--quiet", "-m", name)
        return self.git(self.work, "rev-parse", "HEAD")

    def request(self, old, new, *, proof=True, authorize=None):
        value = {
            "authorized": authorize if authorize is not None
            else ["import", "push", "publish-rewrite"],
            "branch": "topic", "state": "branch", "targetBranch": "main",
            "expectedCommit": new, "expectedPreviousCommit": old,
            "expectedRemoteSha": old, "history": "rewritten",
        }
        if proof:
            value["rewriteProof"] = {
                "artifact_sha256": "a" * 64, "plan_sha256": "b" * 64,
                "expected_old_sha": old, "expected_base_sha": self.base,
                "tree_sha": self.git(self.work, "rev-parse", f"{new}^{{tree}}"),
            }
        return value

    def test_rewritten_non_descendant_publishes_under_exact_lease(self):
        work = self.setUp_repo()
        self.base = self.commit("base")
        old = self.commit("old")
        self.git(work, "push", "origin", f"{old}:refs/heads/topic")
        self.git(work, "checkout", "--quiet", "-b", "sibling", self.base)
        new = self.commit("new")
        request = self.request(old, new)
        self.assertEqual(push(dict(request), work, {}), new)
        self.assertEqual(remote_head(work, "topic"), new)

    def test_stale_exact_lease_refuses_without_moving_the_remote(self):
        work = self.setUp_repo()
        self.base = self.commit("base")
        old = self.commit("old")
        self.git(work, "push", "origin", f"{old}:refs/heads/topic")
        self.git(work, "checkout", "--quiet", "-b", "sibling", self.base)
        new = self.commit("new")
        other = self.commit("other")
        self.git(work, "push", "--force", "origin", f"{other}:refs/heads/topic")
        with self.assertRaises(Stop) as ctx:
            push(self.request(old, new), work, {})
        self.assertEqual(ctx.exception.reason, "push-unknown")
        self.assertEqual(remote_head(work, "topic"), other)

    def test_non_descendant_fast_forward_is_still_refused(self):
        work = self.setUp_repo()
        self.base = self.commit("base")
        old = self.commit("old")
        self.git(work, "push", "origin", f"{old}:refs/heads/topic")
        self.git(work, "checkout", "--quiet", "-b", "sibling", self.base)
        new = self.commit("new")
        request = self.request(old, new, authorize=["import", "push"])
        request["history"] = "fast-forward"
        request.pop("rewriteProof")
        with self.assertRaises(Stop) as ctx:
            push(request, work, {})
        self.assertEqual(ctx.exception.reason, "remote-not-ancestor")
        self.assertEqual(remote_head(work, "topic"), old)

    def test_rewritten_lease_requires_the_explicit_proof(self):
        work = self.setUp_repo()
        self.base = self.commit("base")
        old = self.commit("old")
        self.git(work, "push", "origin", f"{old}:refs/heads/topic")
        self.git(work, "checkout", "--quiet", "-b", "sibling", self.base)
        new = self.commit("new")
        with self.assertRaises(Stop) as ctx:
            push(self.request(old, new, proof=False), work, {})
        self.assertEqual(ctx.exception.reason, "request-malformed")
        self.assertEqual(remote_head(work, "topic"), old)

    def test_target_preflight_requires_the_exact_published_base(self):
        work = self.setUp_repo()
        self.base = self.commit("base")
        old = self.commit("old")
        self.git(work, "push", "origin", f"{self.base}:refs/heads/main")
        request = {"authorized": ["push"], "branch": "topic", "state": "branch",
                   "targetBranch": "main", "expectedBaseSha": self.base}
        branch_preflight(request, work, {})
        (self.work / "main-file").write_text("moved", encoding="utf-8")
        self.git(work, "add", "main-file")
        self.git(work, "commit", "--quiet", "-m", "moved")
        moved = self.git(work, "rev-parse", "HEAD")
        self.git(work, "push", "--force", "origin", f"{moved}:refs/heads/main")
        with self.assertRaises(Stop) as ctx:
            branch_preflight(request, work, {})
        self.assertEqual(ctx.exception.reason, "base-mismatch")


if __name__ == "__main__":
    unittest.main()
