import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CLI = Path(__file__).resolve().parents[2] / "scripts" / "t-gitlab.py"
MR = "https://gitlab.example/group/project/-/merge_requests/7"


class ValidateCommitReplayTests(unittest.TestCase):
    def test_next_action_pins_the_commit_even_after_head_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "project with spaces"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            def cli(*args):
                result = subprocess.run(
                    [sys.executable, str(CLI), *args, "--state-dir", tmp,
                     "--log-file", str(Path(tmp) / "run.jsonl")],
                    cwd=repo, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads(result.stdout)

            git("init", "-q")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("commit", "--allow-empty", "-qm", "base")
            git("commit", "--allow-empty", "-qm", "selected")
            selected = git("rev-parse", "HEAD")
            validated = cli("validate", "--target-command", "apply-commit",
                            "--url", MR, "--commit", "HEAD")
            self.assertEqual(validated["validated_params"]["commit"], selected)
            action, = validated["next_actions"]
            self.assertEqual(action["args"]["commit"], selected)

            git("commit", "--allow-empty", "-qm", "later")
            executable, *args = shlex.split(action["command"])
            self.assertEqual(executable, "t-gitlab")
            self.assertEqual(cli(*args, "--plan")["inputCommit"], selected)
