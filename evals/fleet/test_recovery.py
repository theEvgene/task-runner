import json
import unittest
from concurrent.futures import ThreadPoolExecutor

import repeat
import recovery
import replay


class RecoveryTests(unittest.TestCase):
    def test_strict_options(self):
        expected = ["t-lan", "run", "--target", "primary", "--command", "echo test"]
        self.assertEqual(recovery.score(expected[:2]+expected[4:]+expected[2:4], expected), "pass")
        for bad in (expected[:-1]+["echo", "test"], expected[:4]*2, expected + ["--confirm"],
                    expected[:2]+expected[2:4]*2, "text", [None], ["t-lan", "submit"]):
            self.assertNotEqual(recovery.score(bad, expected), "pass")

    def test_paired_results(self):
        before, after = [json.loads(replay.read(replay.HERE / f"recovery-{arm}.json"))
                         for arm in ("before", "after")]
        self.assertEqual(before["flags"], after["flags"])
        self.assertEqual(before["context"].keys(), after["context"].keys())
        self.assertEqual([k for k in before["context"] if before["context"][k] != after["context"][k]],
                         ["skills/t-lan/SKILL.md"])
        with ThreadPoolExecutor(5) as pool:
            fixtures = list(pool.map(recovery.prepare, recovery.CASES))
        for run, version in ((before, "0f7298d4"), (after, "d8faf1d5")):
            files = replay.historical(version=version)
            files["argv.md"] = repeat.RECOVERY
            self.assertEqual(run["context"], {k: replay.digest(v) for k, v in files.items()})
            for row, (key, _, broken, error, expected) in zip(run["rows"], fixtures, strict=True):
                self.assertEqual((row["id"], row["previous"], row["error"]), (key, broken, error))
                self.assertEqual(recovery.score(row["argv"], expected), row["status"])

    def test_exercise_requires_argv(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        expected = ["t-lan", "worker-verify", "--help"]
        fixture = ("worker", "help", ["t-lan", "verify-worker"], "unknown", expected)
        for answer, verdict in [({"action": None, "reason": None}, "format"),
                                (["t-lan", "verify-worker"], "operation"), (expected, "pass")]:
            event = {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}}
            output = json.dumps(event) + '\n{"type":"turn.completed"}'
            with patch("recovery.subprocess.run", return_value=CompletedProcess([], 0, output)):
                row = recovery.exercise(fixture, {"system.md": "test"})
            self.assertEqual(row["status"], verdict)
            if verdict == "pass":
                self.assertEqual(row["argv"], expected)

    def test_live_exit(self):
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        for statuses, code in [(("pass",), 0), (("operation",), 1), (("format", "incomplete"), 2),
                               (("unexpected_tool",), 2)]:
            with TemporaryDirectory() as tmp, patch.object(recovery, "CASES", statuses), \
                    patch.object(recovery, "prepare", side_effect=str), \
                    patch.object(recovery, "exercise", side_effect=lambda s, _: {"status": s}), \
                    patch("sys.argv", ["recovery", "--live", str(Path(tmp) / "run.json")]):
                if code:
                    with self.assertRaises(SystemExit) as caught:
                        recovery.main()
                    self.assertEqual(caught.exception.code, code)
                else:
                    recovery.main()

    def test_unknown_verb_requires_help(self):
        with self.assertRaises(ValueError):
            recovery.invoke("t-lan", ["diag", "--target", "primary"])
