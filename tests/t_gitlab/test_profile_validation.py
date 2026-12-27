import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from unittest.mock import patch
from pathlib import Path


CLI = Path(__file__).resolve().parents[2] / "scripts" / "t-gitlab.py"
if str(CLI.parent) not in sys.path:
    sys.path.insert(0, str(CLI.parent))

from t_gitlab.cli import main  # noqa: E402

MR_ARGS = ["--url", "https://gitlab.example/group/project/-/merge_requests/7",
           "--expected-sha", "a" * 40]


class ProfileValidationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "calls.jsonl"

    def cli(self, args, cwd=None):
        return subprocess.run(
            [sys.executable, str(CLI), *args, "--state-dir", str(self.root),
             "--log-file", str(self.log)],
            env={**os.environ, "T_OPERATION_TIMINGS_FILE": str(self.root / "timings.jsonl")},
            cwd=cwd or self.root, capture_output=True, text=True,
        )

    def matrix_cli(self, args):
        argv = [*args, "--state-dir", str(self.root), "--log-file", str(self.log)]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"T_OPERATION_TIMINGS": "0"}),
            chdir(self.root),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = main(argv)
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

    def test_both_actions_pin_profile_bytes_and_can_replay_from_another_directory(self):
        profile = self.root / "required checks.json"
        raw = b'{"schema":"pipeline-observer-checks/1","required_jobs":["unit"]}'
        profile.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        proc = self.cli(["validate", "--target-command", "pipeline-verify", *MR_ARGS,
                         "--profile-file", profile.name])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        validated = json.loads(proc.stdout)
        action, = validated["next_actions"]
        self.assertEqual(validated["validated_params"]["profile_sha256"], digest)
        self.assertEqual(action["args"]["profile_sha256"], digest)
        self.assertEqual(Path(action["args"]["profile_file"]), profile.resolve())
        structured = ["pipeline-verify"]
        for key, value in action["args"].items():
            structured.extend(["--" + key.replace("_", "-"), str(value)])
        executable, *command = shlex.split(action["command"])
        self.assertEqual(executable, "t-gitlab")
        profile.write_bytes(raw.replace(b"unit", b"smoke"))
        other = self.root / "other"
        other.mkdir()
        for argv in (command, structured):
            with self.subTest(argv=argv):
                replay = self.cli([*argv, "--plan"], cwd=other)
                self.assertEqual(replay.returncode, 2, replay.stderr + replay.stdout)
                self.assertEqual(json.loads(replay.stdout)["error"]["code"], "profile_digest_mismatch")

    def test_missing_profile_is_structured_and_logged_once_per_invocation(self):
        for argv in (["pipeline-verify", "--plan"], ["validate", "--target-command", "pipeline-verify"]):
            with self.subTest(argv=argv):
                self.log.unlink(missing_ok=True)
                proc = self.cli([*argv, *MR_ARGS])
                self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
                error = json.loads(proc.stdout)["error"]
                self.assertEqual(error["code"], "missing_profile")
                self.assertIn("--profile-file", error["message"])
                entry, = self.log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(json.loads(entry)["error_code"], "missing_profile")
                self.assertEqual(json.loads(entry)["exit_code"], 2)

    def test_validate_and_plan_check_profile_contents_without_submitting(self):
        queue = self.root / "queue"
        jobs = queue / "jobs"
        jobs.mkdir(parents=True)
        key = self.root / "key"
        key.write_bytes(b"k" * 32)
        profile = self.root / "profile.json"
        common = [*MR_ARGS, "--profile-file", str(profile), "--queue", str(queue), "--key-file", str(key)]
        for fields, valid in (
            ({"required_jobs": []}, False),
            ({"required_jobs": False, "required_child_pipelines": ["child"]}, False),
            ({"required_jobs": ["unit"]}, True),
            ({"child_pipelines": ["child"]}, True),
        ):
            profile.write_text(json.dumps({"schema": "pipeline-observer-checks/1", **fields}))
            for argv in (["pipeline-verify", "--plan"], ["validate", "--target-command", "pipeline-verify"]):
                with self.subTest(argv=argv, fields=fields):
                    self.log.unlink(missing_ok=True)
                    proc = self.matrix_cli([*argv, *common])
                    self.assertEqual(proc.returncode, 0 if valid else 2, proc.stdout + proc.stderr)
                    result = json.loads(proc.stdout)
                    self.assertEqual(result["ok"], valid)
                    entry, = self.log.read_text(encoding="utf-8").splitlines()
                    record = json.loads(entry)
                    self.assertEqual(record["exit_code"], proc.returncode)
                    if not valid:
                        self.assertEqual(result["error"]["code"], "invalid_profile")
                        self.assertEqual(record["error_code"], "invalid_profile")
                        self.assertFalse(result.get("next_actions"))
                    self.assertEqual(list(jobs.iterdir()), [])
