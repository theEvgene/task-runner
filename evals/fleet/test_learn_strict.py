import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import learn
from learn_test_support import (
    SENTINEL, clone, digest, edit_json, event, fleet_dir, runner_factory, spec,
    write_json,
)


class LearnStrictTests(unittest.TestCase):
    def inputs(self, folder):
        path = folder / "in.jsonl"
        path.write_text('{"raw": "' + SENTINEL + '"}\n', encoding="utf-8")
        return [str(path)]

    def execute(self, root, runner):
        fleet = fleet_dir(root / "fleet")
        out = root / "run"
        inputs = self.inputs(root)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(learn, "SCRIPT_DIR", fleet), \
                patch.object(learn, "run_command", runner), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = learn.main([*inputs, "--out", str(out)])
        return code, out, stdout.getvalue(), stderr.getvalue()

    def assert_generate_failed(self, code, out, stdout, stderr):
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("stage generate failed", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(SENTINEL, stderr)
        self.assertFalse((out / "report.json").exists())
        self.assertFalse((out / "regrade.json").exists())

    def test_cluster_rejects_boolean_and_float_sessions(self):
        for bad in (True, 1.0):
            with self.subTest(sessions=bad), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                clusters = [{"kind": "jira-compact", "sessions": bad,
                             "priority": "candidate"}]
                runner = runner_factory([event(1)], [], clusters,
                                        blueprint=spec([]))
                code, out, stdout, stderr = self.execute(root, runner)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("stage cluster failed", stderr)
                self.assertFalse((out / "report.json").exists())

    def test_manifest_sessions_reject_bool_and_float_on_stdout_and_disk(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 1, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "observe"},
        ]
        blueprint = spec(clusters)
        rows = {
            "cluster": lambda m, bad: m["clusters"][0].update(sessions=bad),
            "skipped": lambda m, bad: m["skipped"][0].update(sessions=bad),
        }
        for where in ("stdout", "disk"):
            for row, change in rows.items():
                for bad in (True, 1.0):
                    label = f"{where}-{row}-{bad!r}"
                    with self.subTest(label=label), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        calls = []
                        if where == "stdout":
                            bad_manifest = clone(blueprint[0])
                            change(bad_manifest, bad)
                            runner = runner_factory(
                                [event(1)], [], clusters, blueprint=blueprint,
                                generate=bad_manifest,
                                write_manifest=blueprint[0], calls=calls)
                        else:
                            def mutate_disk(out, change=change, bad=bad):
                                edit_json(out / "manifest.json",
                                          lambda m: change(m, bad))
                            runner = runner_factory(
                                [event(1)], [], clusters, blueprint=blueprint,
                                disk_mutate=mutate_disk, calls=calls)
                        code, out, stdout, stderr = self.execute(root, runner)
                        self.assert_generate_failed(code, out, stdout, stderr)
                        self.assertFalse(any(
                            name == "candidate.py" and args[0] == "regrade"
                            for name, args in calls))

    def test_provenance_cluster_sessions_reject_bool_and_float(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        for bad in (True, 1.0):
            with self.subTest(sessions=bad), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def mutate(out, bad=bad):
                    folder = out / "jira-compact"
                    prov = json.loads((folder / "provenance.json").read_text(
                        encoding="utf-8"))
                    prov["cluster"]["sessions"] = bad
                    write_json(folder / "provenance.json", prov)
                    cases = json.loads((folder / "cases.json").read_text(
                        encoding="utf-8"))
                    expected = json.loads((folder / "expected.json").read_text(
                        encoding="utf-8"))
                    tools = json.loads((folder / "tools.json").read_text(
                        encoding="utf-8"))
                    context = {
                        name: (folder / "context" / name).read_text(
                            encoding="utf-8").removesuffix("\n")
                        for name in prov["archived_context"]["files"]
                    }
                    bundle_digest = digest({
                        "provenance": prov, "cases": cases,
                        "expected": expected, "tools": tools,
                        "context": context,
                    })
                    edit_json(folder / "evidence.json",
                              lambda e: e.update(bundle_digest=bundle_digest))

                runner = runner_factory([event(1)], [], clusters,
                                        disk_mutate=mutate)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_generate_failed(code, out, stdout, stderr)

    def test_context_rejects_invalid_and_drive_relative_paths(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        names = (
            "C:foo", "C:/foo", "C:\\foo", "/foo", "//server/share/x",
            "\\\\server\\share\\x", "../foo", "a/../b", "./foo", "a//b", "a/",
        )
        for name in names:
            with self.subTest(path=name), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def mutate(out, name=name):
                    edit_json(
                        out / "jira-compact/provenance.json",
                        lambda p: p["archived_context"].update(
                            files={name: "0" * 64}))

                runner = runner_factory([event(1)], [], clusters,
                                        disk_mutate=mutate)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_generate_failed(code, out, stdout, stderr)


if __name__ == "__main__":
    unittest.main()
