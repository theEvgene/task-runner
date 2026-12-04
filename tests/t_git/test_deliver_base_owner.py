"""Base delivery through the real owners: request writer, bridge submit, import.

Everything runs the public `t-git deliver --intent base` path with the real
`dell_request.py base` writer, the real `lan_bridge.py submit` client, a real
sealed job in a real signed queue, and the real `dell_base_import.py` importer.
The only stand-in is the Lenovo worker executing the sealed export command
exactly as the queue would (the same stand-in the dell_lan fixtures use), so a
positive verdict is impossible without an actual fixture job and its actual
sealed result.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests" / "dell_lan"), str(ROOT / "scripts")]

from dell_fixture import SCRIPTS, ROOT as REPO_ROOT, Workspace  # noqa: E402
from t_git import deliver  # noqa: E402
from t_git.errors import TGitError  # noqa: E402
from t_git.proc import default_runner  # noqa: E402


def git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return proc.stdout.strip()


class OwnerRunner:
    """default_runner plus the real worker stand-in for the base import."""

    def __init__(self, ws: Workspace, *, execute: bool = True):
        self.ws = ws
        self.execute = execute
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if self.execute and any(Path(item).name == "dell_base_import.py"
                                for item in argv):
            job_id = argv[argv.index("--job-id") + 1]
            _, proc = self.ws.run_job(job_id)
            if proc.returncode != 0:
                raise AssertionError(
                    f"lenovo_base_export failed: {proc.stderr[-400:]}")
        return default_runner(argv)


class BaseOwnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = Workspace().build()
        self.receipts = self.root / "receipts"
        self.receipts.mkdir()

    def tearDown(self) -> None:
        self.ws.cleanup()
        self.tmp.cleanup()

    def config(self, *, repo_out: Path, task_wt: Path | None = None,
               fetch_timeout: float = 30) -> Path:
        prep = {"repo": str(self.ws.lenovo), "repo_out": str(repo_out),
                "ref_full": "refs/heads/main",
                "lenovo_checkout": str(self.ws.lenovo)}
        if task_wt is not None:
            prep["task_worktree"] = str(task_wt)
            prep["task_branch"] = "task/base"
        data = {
            "schema": "t-git-deliver-config/1",
            "intent": "base",
            "shared": str(self.ws.shared),
            "queue": str(self.ws.queue),
            "key_file": str(self.ws.key),
            "dialect": "cmd",
            "lenovo_skill_dir": str(REPO_ROOT),
            "lenovo_python": sys.executable,
            "lenovo_driver_dir": str(SCRIPTS),
            "lenovo_checkout": str(self.ws.lenovo),
            "receipt_dir": str(self.receipts),
            "provenance": "fixture",
            "fetch_timeout": fetch_timeout,
            "poll": 0.05,
            "base_prepare": prep,
            "authorize": [],
        }
        path = self.root / "deliver.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_base_delivery_runs_the_real_request_submit_and_import(self) -> None:
        repo_out = self.root / "source-copy"
        task_wt = self.root / "task-worktree"
        runner = OwnerRunner(self.ws)
        payload, code = deliver.deliver(self.config(repo_out=repo_out,
                                                    task_wt=task_wt),
                                        runner=runner)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["baseSha"], self.ws.base)
        self.assertIsNone(payload["reservation"])
        stages = [step["stage"] for step in payload["stages"]]
        self.assertEqual(stages, ["base-request", "base-submit", "base-import"])
        # exactly one real job was submitted through the real bridge client
        jobs = sorted((self.ws.queue / "jobs").glob("*.json"))
        self.assertEqual([path.stem for path in jobs], [payload["jobId"]])
        submit = next(c for c in runner.calls
                      if any(Path(item).name == "lan_bridge.py" for item in c))
        self.assertIn("--expected-cwd", submit)
        self.assertIn("--return-file", submit)
        # the proven base is checked out and installed under its exact ref
        self.assertEqual(git("rev-parse", "HEAD", cwd=task_wt), self.ws.base)
        self.assertEqual(
            git("show-ref", "refs/remotes/origin/main", cwd=task_wt),
            f"{self.ws.base} refs/remotes/origin/main")
        self.assertEqual((repo_out / "work.txt").read_text(encoding="utf-8"),
                         "published base\n")

    def test_base_delivery_reports_unknown_without_the_actual_result(self) -> None:
        # The real submit publishes the job, but without its sealed result the
        # verified import cannot succeed: no baseSha, no worktree, and the
        # same id is kept for the resume instead of a second submit.
        repo_out = self.root / "source-copy"
        runner = OwnerRunner(self.ws, execute=False)
        payload, code = deliver.deliver(
            self.config(repo_out=repo_out, fetch_timeout=1), runner=runner)
        self.assertEqual(code, 3, payload)
        self.assertIsNone(payload["baseSha"])
        self.assertEqual(payload["resubmit"], "forbidden")
        self.assertIn("job_id", payload["nextAction"])
        self.assertEqual(len(list((self.ws.queue / "jobs").glob("*.json"))), 1)
        self.assertNotIn("worktree", payload)
        self.assertFalse(repo_out.exists())

    def test_base_resume_refuses_a_different_signed_source_ref(self) -> None:
        repo_out, task_wt = self.root / "source-copy", self.root / "task"
        cfg = self.config(repo_out=repo_out, task_wt=task_wt, fetch_timeout=1)
        result, code = deliver.deliver(cfg, runner=OwnerRunner(self.ws, execute=False))
        self.assertEqual(code, 3, result)
        job_id = result["jobId"]
        _, worker = self.ws.run_job(job_id)
        self.assertEqual(worker.returncode, 0, worker.stderr)

        inputs = json.loads(cfg.read_text(encoding="utf-8"))
        inputs.update(job_id=job_id, token=result["token"])
        inputs["base_prepare"]["ref_full"] = "refs/heads/team/release"
        cfg.write_text(json.dumps(inputs), encoding="utf-8")
        with self.assertRaises(TGitError) as refusal:
            deliver.deliver(cfg, runner=default_runner)
        self.assertEqual(refusal.exception.details["result"]["reason"], "source-ref-mismatch")
        self.assertFalse(repo_out.exists())
        self.assertFalse(task_wt.exists())

        inputs["base_prepare"]["ref_full"] = "refs/heads/main"
        cfg.write_text(json.dumps(inputs), encoding="utf-8")
        imported, code = deliver.deliver(cfg, runner=default_runner)
        self.assertEqual(code, 0, imported)
        self.assertEqual(imported["jobId"], job_id)
        self.assertEqual(imported["baseSha"], self.ws.base)
        self.assertEqual(len(list((self.ws.queue / "jobs").glob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
