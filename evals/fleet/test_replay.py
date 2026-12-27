import json
import unittest
from unittest.mock import patch

import replay


def cases(name):
    return json.loads(replay.read(replay.HERE / (name + ".json")))


def trace(text):
    return [{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"}]


class ReplayTests(unittest.TestCase):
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
            for report in (before, after):
                self.assertEqual(report["cases"], replay.digest(cases(suite)))
                self.assertEqual([r["id"] for r in report["results"]], [c[0] for c in cases(suite)])
            self.assertEqual(before["runner"], after["runner"])
            changed = {k for k in before["context"] if before["context"][k] != after["context"][k]}
            self.assertEqual(changed, {"skills/t-lan/SKILL.md"} |
                             ({"skills/t-jira/SKILL.md"} if suite != "cases" else set()))
