"""Cold and warm mirror workspaces remain independent after teardown."""

import unittest
from unittest.mock import patch

import mirror_fixture as fixture
from mirror_fixture import BASE_BRANCH, FEATURE_BRANCH, Workspace, git


class WorkspaceTests(unittest.TestCase):
    def workspace(self):
        ws = Workspace()
        self.addCleanup(ws.teardown)
        return ws.build()

    def test_isolated_git_and_service_state(self):
        with patch.object(fixture, "_git_seed", None):
            cold = self.workspace()
            original = [p.read_bytes() for p in (cold.gitlab_state, cold.github_state, cold.mapping)]
            (cold.lenovo / "work.txt").write_text("dirty", encoding="utf-8")
            cold.teardown()
            self.assertFalse(cold.root.exists())
            first = self.workspace()
            for path in (first.gitlab_state, first.github_state, first.mapping, first.key):
                path.write_bytes(b"modified")
            first.queue.mkdir()
            second = self.workspace()

        self.assertEqual((cold.base, cold.feature), (second.base, second.feature))
        self.assertEqual(original, [p.read_bytes() for p in (
            second.gitlab_state, second.github_state, second.mapping)])
        self.assertFalse(second.queue.exists())
        self.assertEqual(second.key.read_bytes(), second.key_bytes)
        self.assertEqual(len({cold.key_bytes, first.key_bytes, second.key_bytes}), 3)
        for ws in (first, second):
            for checkout, origin in ((ws.lenovo, ws.gitlab_origin), (ws.mirror, ws.github_origin)):
                self.assertEqual(git("remote", "get-url", "origin", cwd=checkout), str(origin))
            self.assertEqual(git("status", "--porcelain", cwd=ws.lenovo), "")
            self.assertEqual(git("symbolic-ref", "HEAD", cwd=ws.mirror), "refs/heads/_mirror_scratch")
            self.assertEqual(git("rev-parse", "HEAD", cwd=ws.lenovo), cold.feature)
            self.assertEqual(git("rev-parse", BASE_BRANCH, cwd=ws.gitlab_origin), cold.base)

        git("push", "origin", "--delete", FEATURE_BRANCH, cwd=first.lenovo)
        self.assertEqual(git("rev-parse", FEATURE_BRANCH, cwd=second.gitlab_origin), cold.feature)
        git("fetch", str(first.gitlab_origin), BASE_BRANCH, cwd=first.mirror)
        git("push", "origin", "FETCH_HEAD:refs/heads/main", cwd=first.mirror)
        self.assertEqual(git("rev-parse", BASE_BRANCH, cwd=first.github_origin), cold.base)
        self.assertEqual(git("for-each-ref", cwd=second.github_origin), "")
