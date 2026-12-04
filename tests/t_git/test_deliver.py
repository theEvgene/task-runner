"""Offline contract tests for the one consumer delivery entry."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import deliver
from t_git.errors import TGitError
from t_git.proc import default_runner

JOB = "a" * 32


class Fake:
    def __init__(self, *, branch_outcome="published", base_sha="b" * 40):
        self.calls: list[list[str]] = []
        self.branch_outcome = branch_outcome
        self.base_sha = base_sha

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[0] == "git":
            return default_runner(argv)
        name = next((Path(item).name for item in argv
                     if Path(item).name.endswith(".py")), "")
        if name == "branch_push.py":
            return 0, json.dumps({"outcome": self.branch_outcome, "jobId": JOB,
                                  "branch": "feature/x", "sha": "c" * 40}), ""
        if name == "stage_bundle.py":
            return 0, json.dumps({"outcome": "staged", "tip": "c" * 40}), ""
        if name == "dell_request.py":
            return 0, json.dumps({
                "schema": "dell-lan-request/1", "requestPath": "/share/req.json",
                "requestSha256": "d" * 64, "commandFile": "/share/cmd.txt",
                "receiptScriptPath": "/lenovo/lenovo_publish.py",
                "expectedCwd": "/lenovo/repo"}), ""
        if name == "dell_managed_submit.py":
            return 0, json.dumps({"outcome": "reserved", "jobId": JOB,
                                  "reservation": {"generation": 3}}), ""
        if name == "dell_readback.py":
            return 0, json.dumps({"verdict": "ready", "baseSha": self.base_sha}), ""
        if name == "dell_base_import.py":
            return 0, json.dumps({"verdict": "imported", "baseSha": self.base_sha}), ""
        raise AssertionError(f"unexpected command: {argv}")


class NoDriverCalls(Fake):
    def __call__(self, argv):
        argv = [str(item) for item in argv]
        if argv[0] == "git":
            return default_runner(argv)
        raise AssertionError(f"plan must not execute drivers: {argv}")


class DeliverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "task"
        self._repo()
        self.base = self._git("rev-parse", "HEAD").strip()
        self._git("checkout", "-b", "feature/x")
        (self.repo / "feature.txt").write_text("x\n", encoding="utf-8")
        self._git("add", "feature.txt")
        self._git("commit", "-m", "feature")
        self.tip = self._git("rev-parse", "HEAD").strip()
        self.shared = self.root / "share"
        self.queue = self.root / "queue"
        self.receipts = self.root / "receipts"
        for path in (self.shared, self.queue, self.receipts):
            path.mkdir(parents=True, exist_ok=True)
        self.key = self.root / "queue.key"
        self.key.write_bytes(b"k" * 32)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, *args, cwd=None):
        proc = subprocess.run(["git", "-C", str(cwd or self.repo), *args],
                              capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        return proc.stdout

    def _repo(self):
        self.repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)],
                       capture_output=True, text=True, check=True)
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "test")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "base.txt")
        self._git("commit", "-m", "base")

    def config(self, **overrides):
        data = {
            "schema": "t-git-deliver-config/1",
            "intent": "branch",
            "worktree": str(self.repo),
            "branch": "feature/x",
            "target_branch": "main",
            "base": self.base,
            "host": "gitlab.example",
            "project": "group/app",
            "shared": str(self.shared),
            "queue": str(self.queue),
            "key_file": str(self.key),
            "dialect": "powershell",
            "lenovo_skill_dir": "C:/lenovo/skill",
            "lenovo_python": "C:/lenovo/python.exe",
            "lenovo_checkout": "C:/lenovo/repo",
            "lenovo_worktree": "C:/lenovo/worktree",
            "receipt_dir": str(self.receipts),
            "authorize": ["import", "push"],
            "selection": {"branch": "feature/x"},
        }
        data.update(overrides)
        path = self.root / "deliver.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_branch_intent_publishes_without_creating_an_mr(self) -> None:
        runner = Fake()
        payload, code = deliver.deliver(self.config(), runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["published"])
        self.assertFalse(payload["mrCreated"])
        self.assertEqual(payload["selection"]["commit"], self.tip)
        self.assertEqual(payload["next_actions"][0]["kind"], "publish_mr")
        self.assertTrue(any(Path(item).name == "branch_push.py"
                            for c in runner.calls for item in c))
        configs = list(self.receipts.glob("t-git-branch-config-*.json"))
        self.assertEqual(len(configs), 1)
        written = json.loads(configs[0].read_text(encoding="utf-8"))
        self.assertEqual(written["commit"], self.tip)
        self.assertEqual(written["base"], self.base)

    def test_branch_intent_requires_explicit_push_authorization(self) -> None:
        with self.assertRaises(TGitError) as caught:
            deliver.deliver(self.config(authorize=["import"]), runner=Fake())
        self.assertEqual(caught.exception.code, "mutation-not-authorized")

    def test_transfer_intent_refuses_push_authorization(self) -> None:
        with self.assertRaises(TGitError) as caught:
            deliver.deliver(self.config(intent="transfer", authorize=["import", "push"]),
                            runner=Fake())
        self.assertEqual(caught.exception.code, "mutation-not-authorized")

    def test_transfer_intent_never_publishes(self) -> None:
        runner = Fake()
        payload, code = deliver.deliver(self.config(intent="transfer",
                                                   authorize=["import"]), runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["transferOnly"])
        self.assertFalse(payload["published"])
        names = [next(Path(item).name for item in c if Path(item).name.endswith(".py"))
                 for c in runner.calls if c[0] != "git"]
        self.assertEqual(names, ["stage_bundle.py", "dell_request.py",
                                 "dell_managed_submit.py", "dell_readback.py"])
        request = next(c for c in runner.calls
                       if any(Path(item).name == "dell_request.py" for item in c))
        self.assertIn("transfer", request)
        self.assertEqual(request[request.index("--authorize") + 1], "import")

    def test_plan_executes_nothing(self) -> None:
        payload, code = deliver.deliver(self.config(intent="transfer",
                                                   authorize=["import"]),
                                        runner=NoDriverCalls(), plan=True)
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["planned"])
        stages = [step["stage"] for step in payload["steps"]]
        self.assertEqual(stages, ["stage", "transfer-request"])
        self.assertFalse(list(self.receipts.glob("*")))

    def test_range_selection_resolves_base_and_tip(self) -> None:
        runner = Fake()
        payload, code = deliver.deliver(
            self.config(base="", selection={"range": f"{self.base}..{self.tip}"}),
            runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["selection"], {"mode": "range", "base": self.base,
                                                "commit": self.tip,
                                                "branch": "feature/x"})

    def test_base_intent_returns_base_sha_and_reservation(self) -> None:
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
        self.assertEqual(payload["reservation"], {"generation": 3})
        request = next(c for c in runner.calls
                       if any(Path(item).name == "dell_request.py" for item in c))
        self.assertEqual(request[request.index("--lenovo-checkout") + 1], "C:/lenovo/repo")
        self.assertEqual(request[request.index("--lenovo-skill-dir") + 1], "C:/lenovo/skill")

    def test_base_intent_cuts_the_task_worktree_at_the_proven_base(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
