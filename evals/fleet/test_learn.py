import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import learn
from learn_test_support import (
    SENTINEL, clone, edit_json, event, fleet_dir, proc, runner_factory, spec,
)

class LearnTests(unittest.TestCase):
    def inputs(self, folder):
        first = folder / "one.jsonl"
        second = folder / "two.json"
        first.write_text('{"raw": "' + SENTINEL + '"}\n', encoding="utf-8")
        second.write_text('[' + json.dumps({"raw": SENTINEL}) + ']',
                          encoding="utf-8")
        return [str(first), str(second)]

    def read_tree(self, folder):
        texts = []
        for path in folder.rglob("*"):
            if path.is_file():
                texts.append(path.read_text(encoding="utf-8"))
        return "\n".join(texts)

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

    def test_confirmed_pipeline_merges_events_and_writes_sanitized_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            inputs = self.inputs(root)
            clusters = [{"kind": "jira-compact", "sessions": 2,
                         "priority": "candidate"}]
            blueprint = spec(clusters)
            collected = [event(1), event(2)]
            inner = [event(2), event(3, "lan-timeout", critical=True)]
            calls = []
            runner = runner_factory(
                collected, inner, clusters, blueprint=blueprint, calls=calls)
            with patch.object(learn, "run_command", runner):
                report = learn.run_pipeline(inputs, out, fleet_dir=fleet)
            self.assertEqual(calls, [
                ("collect.py", inputs),
                ("inner.py", inputs),
                ("cluster.py", [str(out / "events.json")]),
                ("candidate.py", ["generate", str(out / "clusters.json"),
                                  "--out", str(out / "bundles")]),
                ("candidate.py", ["regrade", str(out / "bundles")]),
            ])
            self.assertEqual(report["verdict"], "confirmed")
            self.assertEqual(report["schema"], learn.SCHEMA)
            self.assertEqual(report["stages"]["collect"],
                             {"status": "completed", "events": 2})
            self.assertEqual(report["stages"]["inner"],
                             {"status": "completed", "events": 2})
            self.assertEqual(report["stages"]["cluster"],
                             {"status": "completed", "clusters": 1})
            self.assertEqual(report["stages"]["regrade"],
                             {"status": "confirmed"})
            self.assertEqual(json.loads(
                (out / "inner.json").read_text(encoding="utf-8")), inner)
            self.assertEqual(json.loads(
                (out / "events.json").read_text(encoding="utf-8")),
                [event(1), event(2), event(3, "lan-timeout", critical=True)])
            self.assertEqual(json.loads(
                (out / "regrade.json").read_text(encoding="utf-8")),
                blueprint[2])
            self.assertEqual(json.loads(
                (out / "report.json").read_text(encoding="utf-8")), report)
            self.assertEqual(report["digests"]["events"], hashlib.sha256(
                (out / "events.json").read_bytes()).hexdigest())
            self.assertEqual(report["digests"]["manifest"], hashlib.sha256(
                (out / "bundles/manifest.json").read_bytes()).hexdigest())
            self.assertNotIn(str(out), json.dumps(report))
            self.assertNotIn(SENTINEL, self.read_tree(out))

    def test_cli_confirmed_prints_report_and_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clusters = [{"kind": "jira-compact", "sessions": 2,
                         "priority": "candidate"}]
            runner = runner_factory([event(1)], [], clusters)
            code, out, stdout, stderr = self.execute(root, runner)
            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            report = json.loads(stdout)
            self.assertEqual(report["verdict"], "confirmed")
            self.assertEqual(json.loads(
                (out / "report.json").read_text(encoding="utf-8")), report)

    def test_cli_unconfirmed_returns_one_and_keeps_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blueprint = spec([])
            runner = runner_factory([event(1)], [], [], blueprint=blueprint)
            code, out, stdout, stderr = self.execute(root, runner)
            self.assertEqual(code, 1)
            self.assertEqual(stderr, "")
            report = json.loads(stdout)
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertEqual(report["stages"]["regrade"],
                             {"status": "unconfirmed"})
            self.assertTrue((out / "report.json").is_file())
            self.assertEqual(json.loads(
                (out / "regrade.json").read_text(encoding="utf-8")),
                blueprint[2])

    def test_unmapped_cluster_requires_issue_and_unconfirmed(self):
        clusters = [{"kind": "missing-command", "sessions": 2,
                     "priority": "urgent"}]
        blueprint = spec(clusters)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = runner_factory([event(1)], [], clusters, blueprint=blueprint)
            code, out, _, _ = self.execute(root, runner)
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(
                (out / "regrade.json").read_text(encoding="utf-8")), blueprint[2])
        mutations = [
            ("missing", lambda r: r.pop("issues")),
            ("extra", lambda r: r["issues"].append("unmapped-cluster:generic")),
            ("confirmed", lambda r: r.update(verdict="confirmed")),
        ]
        for label, change in mutations:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bad = clone(blueprint[2])
                change(bad)
                runner = runner_factory(
                    [event(1)], [], clusters, blueprint=spec(clusters),
                    regrade=bad, regrade_code=1 if label != "confirmed" else 0)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("stage regrade failed", stderr)
                self.assertFalse((out / "report.json").exists())

    def test_collect_inner_and_cluster_negative_controls(self):
        collect_cases = [
            ("collect-exit", proc(2, SENTINEL, SENTINEL)),
            ("collect-json", proc(0, "{" + SENTINEL)),
            ("collect-shape", proc(
                0, [dict(event(1), **{SENTINEL: SENTINEL})])),
        ]
        for label, response in collect_cases:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runner = runner_factory([], [], [])
                runner = self.with_collect(response, runner)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_failed(code, out, stdout, stderr,
                                   "stage collect failed")
        inner_cases = [
            ("inner-object", {"events": [], "private": SENTINEL}),
            ("inner-wrapper", {"events": [event(1)]}),
            ("inner-extra", [dict(event(1), private=SENTINEL)]),
            ("inner-bad-kind", [event(1, kind="bogus")]),
        ]
        for label, value in inner_cases:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runner = runner_factory(
                    [event(1)], value, [], blueprint=spec([]))
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_failed(code, out, stdout, stderr,
                                   "stage inner failed")
                self.assertFalse((out / "inner.json").exists())
        cluster_cases = [
            ("cluster-kind", [{"kind": "observe", "sessions": 1,
                               "priority": "candidate"}]),
            ("cluster-priority", [{"kind": "jira-compact", "sessions": 1,
                                   "priority": "maybe"}]),
            ("cluster-extra", [{"kind": "jira-compact", "sessions": 1,
                                "priority": "candidate", "private": SENTINEL}]),
        ]
        for label, value in cluster_cases:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runner = runner_factory(
                    [event(1)], [], value, blueprint=spec([]))
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_failed(code, out, stdout, stderr,
                                   "stage cluster failed")

    def with_collect(self, response, runner):
        def run(script, args):
            if Path(script).name == "collect.py":
                return response
            return runner(script, args)
        return run

    def assert_failed(self, code, out, stdout, stderr, expected):
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn(expected, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(SENTINEL, stderr)
        self.assertFalse((out / "report.json").exists())
        self.assertNotIn(SENTINEL, self.read_tree(out))

    def test_manifest_negative_controls(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "observe"},
        ]
        mutations = [
            ("bare", lambda m: (m.clear(), m.update(verdict="confirmed"))),
            ("missing-schema", lambda m: m.pop("schema")),
            ("extra-private", lambda m: m.update(private=SENTINEL)),
            ("clusters-mismatch", lambda m: m["clusters"][0].update(sessions=99)),
            ("digest-mismatch", lambda m: m.update(clusters_digest="0" * 64)),
            ("skipped-mismatch", lambda m: m.update(skipped=[])),
            ("bundles-missing", lambda m: m["bundles"].pop("jira-compact")),
            ("bundles-extra", lambda m: m["bundles"].update(
                **{"lan-timeout": clone(m["bundles"]["jira-compact"])})),
            ("entry-path", lambda m: m["bundles"]["jira-compact"].update(
                path="lan-timeout")),
            ("entry-cases", lambda m: m["bundles"]["jira-compact"].update(
                cases=["argv/fields"])),
            ("entry-evidence", lambda m: m["bundles"]["jira-compact"].update(
                evidence="maybe")),
            ("entry-extra", lambda m: m["bundles"]["jira-compact"].update(
                private=SENTINEL)),
        ]
        for label, change in mutations:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                blueprint = spec(clusters)
                bad = clone(blueprint[0])
                change(bad)
                calls = []
                runner = runner_factory(
                    [event(1)], [], clusters, blueprint=blueprint,
                    generate=bad, write_manifest=blueprint[0], calls=calls)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_failed(code, out, stdout, stderr,
                                   "stage generate failed")
                self.assertFalse(any(
                    name == "candidate.py" and args[0] == "regrade"
                    for name, args in calls))

    def test_bundle_disk_negative_controls(self):
        clusters = [{"kind": "jira-compact", "sessions": 2,
                     "priority": "candidate"}]
        bundle = "jira-compact"

        def missing(path):
            return lambda out: (out / path).unlink()

        def edit(relative, change):
            return lambda out: edit_json(out / relative, change)

        def write(relative, text):
            return lambda out: (out / relative).write_text(text, encoding="utf-8")

        def context_edit(out):
            path = out / bundle / "context" / "system.md"
            path.write_text(path.read_text(encoding="utf-8") + "X\n",
                            encoding="utf-8")

        mutations = [
            ("missing-manifest", missing("manifest.json")),
            ("extra-top", write("extra.json", "{}")),
            ("missing-bundle", lambda out: shutil.rmtree(out / bundle)),
            ("extra-bundle-file", write(bundle + "/extra.json", "{}")),
            ("missing-bundle-file", missing(bundle + "/tools.json")),
            ("provenance-extra", edit(bundle + "/provenance.json",
                                      lambda p: p.update(private=SENTINEL))),
            ("provenance-cluster", edit(
                bundle + "/provenance.json",
                lambda p: p["cluster"].update(sessions=99))),
            ("context-extra", write(bundle + "/context/extra.md", "x\n")),
            ("context-digest", context_edit),
            ("cases-missing", edit(bundle + "/cases.json", lambda v: v.pop())),
            ("cases-extra", edit(
                bundle + "/cases.json", lambda v: v[0].update(private=SENTINEL))),
            ("expected-missing", edit(
                bundle + "/expected.json", lambda v: v.pop("holdout/read"))),
            ("tools-shape", edit(
                bundle + "/tools.json",
                lambda v: v["argv/fields"].update(help=1))),
            ("evidence-digest", edit(
                bundle + "/evidence.json",
                lambda e: e.update(bundle_digest="0" * 64))),
            ("evidence-extra", edit(
                bundle + "/evidence.json",
                lambda e: e.update(private=SENTINEL))),
            ("evidence-status", edit(
                bundle + "/evidence.json",
                lambda e: e["cases"][0]["before"].update(saved_status="bogus"))),
            ("manifest-disk-mismatch", edit(
                "manifest.json", lambda m: m.update(clusters_digest="0" * 64))),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                calls = []
                runner = runner_factory(
                    [event(1)], [], clusters, disk_mutate=mutate, calls=calls)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("stage generate failed", stderr)
                self.assertNotIn(SENTINEL, stderr)
                self.assertFalse((out / "report.json").exists())
                self.assertFalse((out / "regrade.json").exists())
                self.assertFalse(any(
                    name == "candidate.py" and args[0] == "regrade"
                    for name, args in calls))

    def test_regrade_negative_controls(self):
        clusters = [{"kind": "jira-compact", "sessions": 2,
                     "priority": "candidate"}]
        bundle = "jira-compact"
        mutations = [
            ("bare", lambda r: (r.clear(), r.update(verdict="confirmed")), 0),
            ("missing-schema", lambda r: r.pop("schema"), 0),
            ("wrong-schema", lambda r: r.update(schema="other/1"), 0),
            ("extra-private", lambda r: r.update(private=SENTINEL), 0),
            ("issues-unexpected", lambda r: r.update(
                issues=["private-" + SENTINEL]), 0),
            ("bundles-missing", lambda r: r.update(bundles={}), 0),
            ("bundle-digest", lambda r: r["bundles"][bundle].update(
                bundle_digest="0" * 64), 0),
            ("bundle-kind", lambda r: r["bundles"][bundle].update(
                bundle="lan-timeout"), 0),
            ("bundle-extra", lambda r: r["bundles"][bundle].update(
                private=SENTINEL), 0),
            ("bundle-cases-missing", lambda r: r["bundles"][bundle][
                "cases"].pop(), 0),
            ("bundle-verdict", lambda r: r["bundles"][bundle].update(
                verdict="unconfirmed"), 0),
            ("case-extra", lambda r: r["bundles"][bundle]["cases"][0].update(
                private=SENTINEL), 0),
            ("case-expected", lambda r: r["bundles"][bundle]["cases"][0][
                "expected"].append("--bad"), 0),
            ("case-status", lambda r: r["bundles"][bundle]["cases"][0][
                "before"].update(saved_status="bogus"), 0),
            ("case-reason", lambda r: r["bundles"][bundle]["cases"][0].update(
                reason="private-" + SENTINEL), 0),
            ("arm-extra", lambda r: r["bundles"][bundle]["cases"][0][
                "before"].update(private=SENTINEL), 0),
            ("arm-verdict", lambda r: r["bundles"][bundle]["cases"][0][
                "before"].update(verdict="confirmed"), 0),
            ("arm-downgraded", lambda r: r["bundles"][bundle]["cases"][0][
                "before"].update(verdict="unconfirmed",
                                 reason="status-mismatch"), 0),
            ("exit-mismatch", lambda r: None, 1),
        ]
        for label, change, regrade_code in mutations:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                blueprint = spec(clusters)
                bad = clone(blueprint[2])
                change(bad)
                runner = runner_factory(
                    [event(1)], [], clusters, blueprint=blueprint,
                    regrade=bad, regrade_code=regrade_code)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_failed(code, out, stdout, stderr,
                                   "stage regrade failed")
                self.assertFalse((out / "regrade.json").exists())

    def test_missing_stage_scripts_fail_before_output_exists(self):
        for _, missing in learn.STAGES:
            with self.subTest(missing=missing), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fleet = fleet_dir(root / "fleet", missing=(missing,))
                out = root / "run"
                with self.assertRaises(learn.LearnError) as caught:
                    learn.run_pipeline(["input.jsonl"], out, fleet_dir=fleet)
                self.assertIn("missing stage", caught.exception.message)
                self.assertIn(missing, caught.exception.message)
                self.assertFalse(out.exists())

    def test_existing_output_and_bad_inputs_fail_without_running_stages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            out.mkdir()
            marker = out / "keep.txt"
            marker.write_text("keep", encoding="utf-8")

            def forbidden(*args):
                raise AssertionError("stage must not run")

            with patch.object(learn, "SCRIPT_DIR", fleet), \
                    patch.object(learn, "run_command", forbidden):
                for args, message in (
                    (["in.jsonl", "--out", str(out)],
                     "output path already exists"),
                    (["-", "--out", str(root / "other")],
                     "stdin input is not supported"),
                ):
                    stderr = io.StringIO()
                    with self.subTest(args=args), \
                            contextlib.redirect_stderr(stderr):
                        self.assertEqual(learn.main(args), 2)
                    self.assertIn(message, stderr.getvalue())
                    self.assertNotIn("Traceback", stderr.getvalue())
            self.assertEqual(marker.read_text(encoding="utf-8"), "keep")
            with self.assertRaises(learn.LearnError):
                learn.run_pipeline([], root / "empty", fleet_dir=fleet)
            self.assertFalse((root / "other").exists())
            self.assertFalse((root / "empty").exists())


if __name__ == "__main__":
    unittest.main()
