"""Offline topology: real Git refs, mock provider transport, durable attempt journal double."""
import copy
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.sync_base_core import SyncError, sync


def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)
    return p.stdout.strip() if check else p.returncode


class Store:
    def __init__(self):
        self.rows = {}

    @contextmanager
    def operation_lock(self, op_id):
        yield

    def get_operation(self, op_id):
        return copy.deepcopy(self.rows.get(op_id))

    def upsert_operation(self, op_id, fields):
        self.rows.setdefault(op_id, {}).update(copy.deepcopy(fields))


class Source:
    def __init__(self, repo, job):
        self.repo = repo
        self.tip = git(repo, "rev-parse", "refs/heads/main")
        self.evidence = {"sha": self.tip, "job_id": job, "provenance": "fixture"}

    def assert_fresh(self, *, after=None, exclude_job=None):
        if exclude_job == self.evidence["job_id"]:
            raise SyncError("post-plan-source-export-required", 3)


class Topology:
    def __init__(self, root):
        self.root = root
        self.lenovo = root / "lenovo"
        self.lenovo.mkdir()
        git(self.lenovo, "init", "-q", "-b", "main")
        self.old = self.commit(self.lenovo, "base")
        self.remote = root / "remote.git"
        git(root, "clone", "-q", "--bare", str(self.lenovo), str(self.remote))
        self.github = root / "github.git"
        git(root, "clone", "-q", "--bare", str(self.lenovo), str(self.github))
        self.local = root / "local"
        git(root, "clone", "-q", str(self.lenovo), str(self.local))
        git(self.local, "checkout", "-qb", "feature")
        producer = root / "producer"
        git(root, "clone", "-q", str(self.remote), str(producer))
        self.new = self.commit(producer, "remote-only")
        git(producer, "push", "-q", "origin", "main")
        self.source = root / "source"
        git(root, "clone", "-q", str(self.remote), str(self.source))
        self.binding = {"targets": ["github", "local"], "branch": "main"}
        self.targets = ["github", "local"]
        self.writes = []
        self.lose = False
        self.fail_readback = False
        self.dirty_after_github = False

    def commit(self, repo, text):
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-qm", text)
        return git(repo, "rev-parse", "HEAD")

    def observe(self):
        if self.fail_readback:
            raise OSError("readback unavailable")
        github = git(self.github, "rev-parse", "refs/heads/main")
        local = git(self.local, "rev-parse", "refs/heads/main")
        checked = git(self.local, "symbolic-ref", "HEAD") == "refs/heads/main"
        dirty = bool(git(self.local, "status", "--porcelain"))
        return {"github_sha": github, "targets": {"github": {"sha": github, "blocker": None},
                "local": {"sha": local, "common_dir": str(self.local / ".git"),
                          "blocker": "dirty-worktree" if dirty else "target-checked-out" if checked else None}}}

    def ancestor(self, source, old):
        return git(source.repo, "merge-base", "--is-ancestor", old, source.tip, check=False) == 0

    def stage(self, source, key, op_id):
        repo = self.github if key == "github" else self.local
        git(repo, "fetch", "-q", "--no-tags", str(source.repo), "refs/heads/main:refs/fixture/stage")
        assert git(repo, "rev-parse", "refs/fixture/stage") == source.tip

    def write(self, source, key, old, op_id):
        repo = self.github if key == "github" else self.local
        git(repo, "update-ref", "refs/heads/main", source.tip, old)
        self.writes.append(key)
        if self.dirty_after_github and key == "github":
            (self.local / "untracked").write_text("dirty")
        if self.lose and key == "github":
            self.fail_readback = True
            raise OSError("lost push response")


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.top = Topology(Path(self.tmp.name))
        self.store = Store()

    def run_sync(self, plan=False, pin=None, job="apply"):
        return sync(adapter=self.top, source=Source(self.top.source, job), store=self.store,
                    op_id="fixture", plan_only=plan, plan_sha256=pin)

    def plan(self):
        result = self.run_sync(True, job="plan")
        self.assertEqual(self.top.writes, [])
        return result

    def test_remote_not_stale_lenovo_and_two_fast_forwards(self):
        p = self.plan()
        self.assertEqual(p["plan"]["source"]["sha"], self.top.new)
        self.assertEqual(git(self.top.lenovo, "rev-parse", "HEAD"), self.top.old)
        self.assertEqual([x["relation"] for x in p["plan"]["actions"]], ["fast-forward", "fast-forward"])
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["outcome"], result["write_attempts"], result["verified_updates"]), ("synced", 2, 2))
        self.assertEqual(self.top.writes, ["github", "local"])
        self.assertEqual(git(self.top.local, "rev-parse", "HEAD"), self.top.old)
        self.assertEqual(self.run_sync(pin=p["plan_sha256"])["cached"], True)

    def test_diverged_github_blocks_before_any_write(self):
        diverged = self.top.root / "diverged"
        git(self.top.root, "clone", "-q", str(self.top.github), str(diverged))
        self.top.commit(diverged, "not in remote history")
        git(diverged, "push", "-q", "origin", "main")
        p = self.plan()
        self.assertEqual(p["plan"]["actions"][0]["blocker"], "not-fast-forward")
        with self.assertRaisesRegex(SyncError, "plan-blocked"):
            self.run_sync(pin=p["plan_sha256"])

    def test_checked_out_and_dirty_local_block_before_github(self):
        git(self.top.local, "checkout", "-q", "main")
        p = self.plan()
        self.assertEqual(p["plan"]["actions"][1]["blocker"], "target-checked-out")
        self.store = Store()
        (self.top.local / "untracked").write_text("dirty")
        p = self.plan()
        self.assertEqual(p["plan"]["actions"][1]["blocker"], "dirty-worktree")

    def test_drift_rejects_apply(self):
        p = self.plan()
        git(self.top.github, "fetch", "-q", str(self.top.source), "refs/heads/main:refs/heads/main")
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["outcome"], result["reason"], result["write_attempts"]), ("blocked", "target-drift", 0))

    def test_source_advance_requires_new_plan(self):
        p = self.plan()
        self.top.commit(self.top.source, "remote moved again")
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["reason"], result["write_attempts"]), ("source-drift", 0))

    def test_lost_push_response_resume_does_not_repeat(self):
        p = self.plan()
        self.top.lose = True
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["outcome"], result["write_attempts"]), ("unknown", 1))
        self.top.fail_readback = False
        result = self.run_sync(pin=p["plan_sha256"], job="resume")
        self.assertEqual((result["outcome"], result["verified_updates"]), ("synced", 2))
        self.assertEqual(self.top.writes, ["github", "local"])

    def test_partial_after_one_verified_write_resumes_only_remaining_target(self):
        p = self.plan()
        self.top.dirty_after_github = True
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["outcome"], result["reason"], result["write_attempts"], result["verified_updates"]),
                         ("partial", "dirty-worktree", 1, 1))
        self.assertEqual(self.top.writes, ["github"])
        (self.top.local / "untracked").unlink()
        result = self.run_sync(pin=p["plan_sha256"], job="resume")
        self.assertEqual((result["outcome"], result["verified_updates"]), ("synced", 2))
        self.assertEqual(self.top.writes, ["github", "local"])

    def test_equal_targets_noop(self):
        for repo in [self.top.github, self.top.local]:
            git(repo, "fetch", "-q", str(self.top.source), "refs/heads/main:refs/heads/main")
        p = self.plan()
        result = self.run_sync(pin=p["plan_sha256"])
        self.assertEqual((result["outcome"], result["write_attempts"]), ("no-op", 0))

    def test_same_source_job_refused(self):
        p = self.plan()
        with self.assertRaisesRegex(SyncError, "post-plan-source-export-required"):
            self.run_sync(pin=p["plan_sha256"], job="plan")
        self.assertEqual(self.top.writes, [])


if __name__ == "__main__":
    unittest.main()
