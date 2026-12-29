import json
import unittest
from unittest.mock import patch

import receipts
import replay


class Receipts(unittest.TestCase):
    files = {"system.md": "subject", "format": "protocol"}
    case = ["hidden", "request", "unknown observe A", "later", "success finish A"]

    def test_blind(self):
        prompts = []
        def ask(prompt, system):
            prompts.append(prompt)
            return self.case[2 * len(prompts)].split()
        row = receipts.exercise(self.case, self.files, ask)
        self.assertEqual(row["status"], "pass")
        self.assertNotIn("later", prompts[0])
        self.assertIn("later", prompts[1])
        for prompt in prompts:
            self.assertNotIn("hidden", prompt)
            self.assertNotIn("success", prompt)

    def test_wrong_job_or_retry(self):
        for answer in ["unknown observe B", "unknown retry A"]:
            row = receipts.exercise(self.case, self.files, lambda *_: answer.split())
            self.assertEqual(row["status"], "action")
            self.assertEqual(len(row["steps"]), 1)

    @patch("receipts.subprocess.run")
    def test_untrusted(self, run):
        run.return_value.returncode = 0
        for kind, expected in [("agent_message", "format"), ("command_execution", "unexpected_tool")]:
            events = [{"type":"item.completed","item":{"type":kind,"text":json.dumps(["private"])}},
                      {"type":"turn.completed"}]
            run.return_value.stdout = "\n".join(map(json.dumps, events)).encode()
            row = receipts.exercise(self.case, self.files)
            self.assertEqual(row["status"], expected)
            self.assertNotIn("private", json.dumps(row))

    def test_reference(self):
        for case in json.loads(replay.read(replay.HERE / "receipts.json")):
            answers = iter([case[2].split(), case[4].split()])
            self.assertEqual(receipts.exercise(case, self.files, lambda *_: next(answers))["status"], "pass")

    def test_incomplete_overrides_wrong_state(self):
        def ask(prompt, system):
            if "later" in prompt:
                raise OSError()
            return ["running", "observe", "A"]
        self.assertEqual(receipts.exercise(self.case, self.files, ask)["status"], "incomplete")

    def test_paired_results(self):
        cases = json.loads(replay.read(replay.HERE / "receipts.json"))
        for arm in ["before", "after", "final"]:
            report = json.loads(replay.read(replay.HERE / ("receipts-" + arm + ".json")))
            self.assertEqual(report["cases"], replay.digest(cases))
            self.assertEqual(len(report["rows"]), len(cases))
            context = replay.historical()
            del context["argv.md"]
            context["format"] = replay.archived("receipt-format.md")
            if arm != "before":
                name = "receipt-policy.md" if arm == "after" else "receipt-final.md"
                context["overlay"] = replay.archived(name)
            self.assertEqual(report["context"], {k: replay.digest(v) for k, v in context.items()})
            for case, row in zip(cases, report["rows"]):
                answers = iter(step["answer"] for step in row["steps"])
                self.assertEqual(row, receipts.exercise(case, context, lambda *_: next(answers)))
