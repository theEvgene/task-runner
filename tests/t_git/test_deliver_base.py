"""Base-intent delivery contract tests (Fake-driver doubles).

Split from `test_deliver.py` to keep each test module within the repository's
file-token guard; the real-owner base fixture lives in
`test_deliver_base_owner.py`.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

from test_deliver import JOB, DeliverTests, Fake  # noqa: E402
from t_git import deliver  # noqa: E402
from t_git.errors import TGitError  # noqa: E402


class BaseIntentTests(DeliverTests):
    def test_import_unknown_keeps_the_same_job(self) -> None:
        runner = Fake(import_exit=3)
        payload, code = deliver.deliver(
            self.config(intent="base", base_prepare={
                "repo": str(self.repo), "repo_out": str(self.root / "source"),
                "ref_full": "refs/heads/main",
                "lenovo_checkout": "C:/lenovo/repo"}, authorize=[]),
            runner=runner)
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["jobId"], JOB)
        self.assertEqual(payload["resubmit"], "forbidden")
        self.assertIsNone(payload["baseSha"])
        submits = [c for c in runner.calls
                   if any(Path(item).name == "lan_bridge.py" for item in c)]
        self.assertEqual(len(submits), 1)
        self.assertIn("job_id", payload["nextAction"])

    def test_resume_the_bound_job_without_resubmitting(self) -> None:
        runner = Fake()
        payload, code = deliver.deliver(
            self.config(intent="base", token="0123456789abcdef", job_id=JOB,
                        base_prepare={
                            "repo": str(self.repo),
                            "repo_out": str(self.root / "source"),
                            "ref_full": "refs/heads/main",
                            "lenovo_checkout": "C:/lenovo/repo"},
                        authorize=[]),
            runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["jobId"], JOB)
        self.assertNotIn("lan_bridge.py",
                         [Path(item).name for c in runner.calls for item in c])
        self.assertNotIn("dell_managed_submit.py",
                         [Path(item).name for c in runner.calls for item in c])
        self.assertIn("dell_base_import.py",
                      [Path(item).name for c in runner.calls for item in c])

    def test_submits_through_the_standard_bridge_owner(self) -> None:
        runner = Fake()
        cfg = self.config(
            intent="base", base_prepare={
                "repo": str(self.repo), "repo_out": str(self.root / "source"),
                "ref_full": "refs/heads/main",
                "lenovo_checkout": "C:/lenovo/repo"},
            authorize=[])
        payload, code = deliver.deliver(cfg, runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["baseSha"], "b" * 40)
        # dell-lan-base-request/1 is not a managed write: the standard signed
        # bridge client owns the submit, and the base route carries no
        # reservation claim.
        self.assertIsNone(payload["reservation"])
        names = [Path(item).name for c in runner.calls for item in c
                 if Path(item).name.endswith(".py")]
        self.assertIn("lan_bridge.py", names)
        self.assertNotIn("dell_managed_submit.py", names)
        submit = next(c for c in runner.calls
                      if any(Path(item).name == "lan_bridge.py" for item in c))
        # --cwd is the request's expected working directory, sealed as the
        # job's own expectation.
        self.assertEqual(submit[submit.index("--cwd") + 1], "/lenovo/repo")
        self.assertEqual(submit[submit.index("--expected-cwd") + 1], "/lenovo/repo")
        self.assertIn("--return-file", submit)
        request = next(c for c in runner.calls
                       if any(Path(item).name == "dell_request.py" for item in c))
        self.assertEqual(request[request.index("--lenovo-checkout") + 1], "C:/lenovo/repo")
        self.assertEqual(request[request.index("--lenovo-skill-dir") + 1], "C:/lenovo/skill")
        self.assertEqual(request[request.index("--lenovo-driver-dir") + 1],
                         "C:\\lenovo\\skill\\scripts\\dell_lan")

    def test_cuts_the_task_worktree_at_the_proven_base(self) -> None:
        source = self.root / "source-copy"
        source.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(source)],
                       capture_output=True, text=True, check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.email",
                        "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.name", "test"],
                       check=True)
        (source / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-m", "base"],
                       check=True)
        base_sha = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
        runner = Fake(base_sha=base_sha)
        task_wt = self.root / "task-worktree"
        cfg = self.config(
            intent="base", base_prepare={
                "repo": str(self.repo), "repo_out": str(source),
                "ref_full": "refs/heads/main",
                "lenovo_checkout": "C:/lenovo/repo",
                "task_worktree": str(task_wt), "task_branch": "task/base"},
            authorize=[])
        payload, code = deliver.deliver(cfg, runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["baseSha"], base_sha)
        self.assertEqual(payload["worktree"]["baseSha"], base_sha)
        head = subprocess.run(["git", "-C", str(task_wt), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(head, base_sha)
        tracking = subprocess.run(
            ["git", "-C", str(task_wt), "rev-parse", "refs/remotes/origin/main"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(tracking, base_sha)
        self.assertEqual(payload["worktree"]["trackingRef"]["sha"], base_sha)

    def _seed_source_copy(self, name: str) -> tuple[Path, str]:
        source = self.root / name
        source.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(source)],
                       capture_output=True, text=True, check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.email",
                        "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(source), "config", "user.name", "test"],
                       check=True)
        (source / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(source), "commit", "-m", "base"],
                       check=True)
        sha = subprocess.run(["git", "-C", str(source), "rev-parse", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        return source, sha

    def test_nested_base_ref_writes_only_its_exact_tracking_ref(self) -> None:
        # Actual git readback: refs/heads/team/main is the branch team/main,
        # so the verified SHA goes into refs/remotes/origin/team/main and
        # never into refs/remotes/origin/main.
        source, base_sha = self._seed_source_copy("nested-source")
        task_wt = self.root / "nested-task"
        cfg = self.config(
            intent="base", target_branch="team/main", base_prepare={
                "repo": str(self.repo), "repo_out": str(source),
                "ref_full": "refs/heads/team/main",
                "lenovo_checkout": "C:/lenovo/repo",
                "task_worktree": str(task_wt), "task_branch": "task/base"},
            authorize=[])
        payload, code = deliver.deliver(cfg, runner=Fake(base_sha=base_sha))
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["worktree"]["trackingRef"],
                         {"ref": "refs/remotes/origin/team/main",
                          "sha": base_sha})
        tracking = subprocess.run(
            ["git", "-C", str(task_wt), "show-ref", "refs/remotes/origin/team/main"],
            capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(tracking, f"{base_sha} refs/remotes/origin/team/main")
        self.assertEqual(subprocess.run(
            ["git", "-C", str(task_wt), "show-ref", "refs/remotes/origin/main"],
            capture_output=True, text=True, check=False).returncode, 1)

    def test_contradictory_base_target_is_refused_before_any_ref(self) -> None:
        source, _ = self._seed_source_copy("contradictory-source")
        runner = Fake()
        cfg = self.config(
            intent="base", base_prepare={
                "repo": str(self.repo), "repo_out": str(source),
                "ref_full": "refs/heads/team/main",
                "lenovo_checkout": "C:/lenovo/repo"},
            authorize=[])
        with self.assertRaises(TGitError) as caught:
            deliver.deliver(cfg, runner=runner)
        self.assertEqual(caught.exception.code, "config-invalid")
        self.assertIn("target_branch", caught.exception.message)
        self.assertEqual(runner.calls, [])


if __name__ == "__main__":
    unittest.main()
