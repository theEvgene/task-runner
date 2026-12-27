import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import encoding_replay
import receipts
import repeat
import replay
import target


def load(name):
    return json.loads(replay.read(replay.HERE / (name + ".json")), object_pairs_hook=replay.unique)


class Repeated(unittest.TestCase):
    def test_preflight_failure_is_incomplete(self):
        for error in (FileNotFoundError("node"), ValueError("invalid dependency"),
                      subprocess.TimeoutExpired("node", 30)):
            output = Mock()
            diagnostic = io.StringIO()
            with self.subTest(error=error), patch.object(repeat, "contexts", return_value={}), \
                    patch.object(repeat.recovery, "prepare", side_effect=error), \
                    contextlib.redirect_stderr(diagnostic):
                self.assertEqual(repeat.compare({}, output), 2)
                self.assertIn("Incomplete preflight", diagnostic.getvalue())
                self.assertIn(type(error).__name__, diagnostic.getvalue())
                output.open.assert_not_called()

    def test_encoding(self):
        encoding_replay.main()
        case = load("encoding-cases")["cases"][0]
        with self.assertRaises(UnicodeDecodeError):
            encoding_replay.reproduce(dict(case, offset=10))
        with self.assertRaises(ValueError):
            encoding_replay.reproduce(dict(case, value=0x80))

    def test_paired_commands(self):
        data = repeat.saved()
        self.assertEqual(len(repeat.plan()), 108)
        repeat.contexts(data)
        counts = repeat.audit(data)
        self.assertEqual(sum(v["pass"] for v in counts.values()), 88)
        data["arms"]["argv/d8faf1d5"]["trials"].popitem()
        with self.assertRaises(ValueError):
            repeat.audit(data)

    def regrade(self, case, files, trial):
        status, *answers = trial
        self.assertTrue(all(receipts.valid(x.split()) for x in answers))
        with contextlib.redirect_stdout(io.StringIO()):
            row = receipts.exercise(case, files, lambda *_: answers.pop(0).split())
        self.assertEqual(answers, [])
        self.assertEqual(row["status"], status)
        return row

    def test_confirmation(self):
        cases = load("receipts")
        reports = load("confirm3")
        self.assertEqual(reports["final"]["results"]["ready"], ["action", "unknown inspect B"])
        for arm in ("baseline", "policy", "final"):
            report = reports[arm]
            files = target.context("final", historical=True)
            if arm == "baseline":
                del files["overlay"]
            if arm == "policy":
                files["overlay"] = replay.archived("receipt-policy.md")
            self.assertEqual(report["cases"], replay.digest(cases))
            self.assertEqual(report["context"], {k: replay.digest(v) for k, v in files.items()})
            for case in cases:
                self.regrade(case, files, report["results"][case[0]])

    def test_paired_receipts(self):
        for independent in (False, True):
            data = load("independent-results" if independent else "target-results")
            rows = data["rows"]
            jobs = target.plan(independent)
            self.assertEqual(len(rows), len(jobs))
            self.assertEqual(data["model"], receipts.MODEL)
            for (arm, i, case), result in zip(jobs, rows):
                self.assertEqual(result[:3], [arm, i, case[0]])
                files = target.context(arm, historical=True)
                self.assertEqual(data["contexts"][arm], replay.digest(files))
                self.regrade(case, files, result[3:])

    def test_cli_rejects_bad_inputs_before_output(self):
        for script, fixture, args in (
            ("repeat", "argv", []),
            ("repeat", "holdout", ["--live", "out"]),
            ("repeat", "repeat-1227", ["--live", "out"]),
            ("target", "receipts", []),
            ("target", "controls", ["--live", "out"]),
            ("target", "independent", ["--independent", "--live", "out"]),
        ):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                for name in ("repeat", "target", "replay", "receipts", "recovery"):
                    shutil.copy(replay.HERE / (name + ".py"), root)
                for name in (*replay.PAIRED_FIXTURES, "repeat-1227"):
                    if name != fixture:
                        shutil.copy(replay.HERE / (name + ".json"), root)
                for content in (None, "{", '[["ready"]]', '{"arms":{},"arms":{}}'):
                    with self.subTest(script=script, fixture=fixture, content=content):
                        if content:
                            (root / (fixture + ".json")).write_text(content, encoding="utf-8")
                        result = subprocess.run(
                            [sys.executable, script + ".py", *args], cwd=root,
                            capture_output=True, text=True, timeout=15, env={"PATH": ""})
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("Incomplete preflight", result.stderr)
                        self.assertIn(fixture + ".json", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertFalse((root / "out").exists())

    def test_strict_trial_matrix(self):
        for invalid in ({"pass": 1, "wrong": 2, "format": 3}, ["pass"] * 2,
                        ["pass", "pass", None], ["pass"] * 4):
            data = repeat.saved()
            trials = next(iter(data["arms"].values()))["trials"]
            trials[next(iter(trials))] = invalid
            with self.assertRaises(ValueError):
                repeat.audit(data)
        data = repeat.saved()
        data["arms"]["extra"] = {"trials": {}}
        with self.assertRaises(ValueError):
            repeat.audit(data)
        del data["arms"]["extra"]
        next(iter(data["arms"].values()))["trials"]["extra"] = []
        with self.assertRaises(ValueError):
            repeat.audit(data)

    def test_cli_output_collision(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "existing"
            out.write_bytes(b"keep")
            for script in ("repeat.py", "target.py"):
                result = subprocess.run(
                    [sys.executable, replay.HERE / script, "--live", out],
                    capture_output=True, text=True, timeout=15, env={"PATH": ""})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("trial output", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(out.read_bytes(), b"keep")

    def test_output_write_error(self):
        from unittest.mock import mock_open
        for module in (repeat, target):
            stream = mock_open()
            stream.return_value.write.side_effect = OSError("disk full")
            diagnostic = io.StringIO()
            with patch.object(Path, "open", stream), contextlib.redirect_stderr(diagnostic), \
                    patch.object(module, "plan", return_value=[("argv/version", 0, "key")]):
                if module is repeat:
                    with patch.object(repeat, "contexts", return_value={"argv/version": {}}), \
                            patch.object(repeat.recovery, "prepare"), \
                            patch.object(replay, "run", return_value={"status": "pass"}):
                        code = repeat.compare({}, Path("out"), {"argv": [["key"]], "holdout": []})
                else:
                    with patch.object(sys, "argv", ["target.py", "--live", "out"]), \
                            patch.object(Path, "exists", return_value=False), \
                            patch.object(target, "context"), \
                            patch.object(target, "exercise", return_value={"status": "pass"}):
                        code = target.main()
                self.assertEqual(code, 2)
                stream.return_value.write.assert_called_once()
                self.assertIn("trial output", diagnostic.getvalue())
