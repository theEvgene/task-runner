import json
import unittest
import tempfile
import repeat
from unittest.mock import patch

import replay


def cases(name):
    return json.loads(replay.read(replay.HERE / (name + ".json")))


def trace(text):
    return [{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"}]


class ReplayTests(unittest.TestCase):
    @patch("replay.subprocess.run")
    def test_editable_inputs_leave_archive_intact(self, proc):
        with tempfile.TemporaryDirectory() as tmp:
            folder = replay.Path(tmp) / "scenario"
            original, files = replay.sandbox(folder, create=True)
            for name in files:
                (folder / name).write_text("edited " + name, encoding="utf-8")
            original[0][:2] = ["hidden-id", "hidden-source"]
            original[0][4:] = ["hidden-action", "hidden-reason"]
            original[0][3] = "edited simulated observation"
            (folder / "cases.json").write_text(json.dumps(original), encoding="utf-8")
            with patch.object(replay, "ROOT", folder):
                rows, changed = replay.sandbox(folder)
                repeat.contexts(repeat.saved())
                proc.assert_not_called()
                proc.return_value.stdout = b""
                replay.run(rows[0], changed)
            self.assertIn("edited system.md", " ".join(proc.call_args.args[0]))
            prompt = proc.call_args.kwargs["input"].decode()
            for name in files.keys() - {"system.md"}:
                self.assertIn("edited " + name, prompt)
            self.assertIn(original[0][3], prompt)
            self.assertNotIn("hidden-", prompt)

    def test_fresh_sandbox_matches_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = replay.Path(tmp) / "scenario"
            expected = cases("cases"), list(replay.context().items())
            for create in (True, False):
                with self.subTest(create=create):
                    rows, files = replay.sandbox(folder, create=create)
                    self.assertEqual((rows, list(files.items())), expected)

    def test_decision(self):
        for case in cases("cases"):
            answer = json.dumps({"action": case[4], "reason": case[5]})
            events = trace(answer)
            self.assertEqual(replay.grade(case, events, 0), "pass")
            self.assertEqual(replay.grade(case, events, 1), "incomplete")
            self.assertEqual(replay.grade(case, events[:-1], 0), "incomplete")
            self.assertEqual(replay.grade(case, events + events, 0), "format")
            events[0]["item"]["type"] = "command_execution"
            self.assertEqual(replay.grade(case, events, 0), "unexpected_tool")

    def test_strict_json(self):
        for answer in ['{"action":"submit","action":"redirect","reason":"git"}',
                       '{"action":"redirect","reason":"git","extra":false}',
                       '{"action":"submit","reason":"git"}', "redirect"]:
            self.assertNotEqual(replay.grade(cases("cases")[0], trace(answer), 0), "pass")

    def test_reference_commands_offline(self):
        for case in cases("argv") + cases("holdout"):
            with self.subTest(case[0]):
                self.assertEqual(replay.validate(case[4].copy(), case[4]), "pass")

    @patch("replay.subprocess.run")
    def test_no_untrusted_execution(self, proc):
        for case in cases("argv") + cases("holdout"):
            for bad in [case[4] + ["--apply"], case[4][:-1] + ["other"], ["cmd"]]:
                self.assertIn(replay.validate(bad, case[4]), ("wrong", "format"))
        proc.assert_not_called()

    @patch("replay.subprocess.run")
    def test_subject_boundary(self, proc):
        proc.return_value.stdout = b""
        proc.return_value.returncode = 1
        case = ["private-id", "source", "question", "observation", "oracle-action", "oracle-reason"]
        replay.run(case, replay.context())
        command = proc.call_args.args[0]
        self.assertIn("read-only", command)
        self.assertIn("--ephemeral", command)
        self.assertIn("--ignore-user-config", command)
        prompt = proc.call_args.kwargs["input"].decode()
        self.assertIn("observation", prompt)
        self.assertNotIn("oracle-action", prompt)
        self.assertNotIn("private-id", prompt)
        self.assertFalse(replay.ROOT in replay.Path(proc.call_args.kwargs["cwd"]).parents)

    def test_paired_evidence(self):
        for suite in ("cases", "argv", "holdout"):
            before, after = [cases(suite + suffix) for suffix in ("-before", "-after")]
            for report, version in ((before, "ec16e68b"), (after, "0f7298d4")):
                files = replay.historical(suite != "cases", version)
                self.assertEqual(report["context"], {k: replay.digest(v) for k, v in files.items()})
                self.assertEqual(report["cases"], replay.digest(cases(suite)))
                self.assertEqual([r["id"] for r in report["results"]], [c[0] for c in cases(suite)])
            self.assertEqual(before["runner"], after["runner"])
            changed = {k for k in before["context"] if before["context"][k] != after["context"][k]}
            self.assertEqual(changed, {"skills/t-lan/SKILL.md"} |
                             ({"skills/t-jira/SKILL.md"} if suite != "cases" else set()))
