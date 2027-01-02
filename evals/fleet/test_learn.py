import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import learn

SENTINEL = "RAW-PRIVATE-SENTINEL-7391"
MANIFEST = {"schema": learn.CANDIDATE_MANIFEST_SCHEMA, "bundles": {}}
REGRADE = {"schema": learn.REGRADE_SCHEMA, "verdict": "confirmed"}


def sid(number):
    return f"{number:064x}"


def event(number, kind="jira-compact", source="codex",
          critical=False, regression=False):
    return {
        "session": sid(number), "kind": kind, "source": source,
        "critical": critical, "regression": regression,
    }


def proc(code, payload, stderr=""):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(returncode=code, stdout=text, stderr=stderr)


def fleet_dir(root, missing=()):
    root.mkdir(parents=True, exist_ok=True)
    for _, name in learn.STAGES:
        if name not in missing:
            (root / name).write_text("# fake stage\n", encoding="utf-8")
    return root


def runner_factory(collected, inner, clusters, regrade=None,
                   regrade_code=0, create_manifest=True, calls=None):
    regrade = REGRADE if regrade is None else regrade

    def run(script, args):
        name = Path(script).name
        if calls is not None:
            calls.append((name, list(args)))
        if name == "collect.py":
            return proc(0, collected)
        if name == "inner.py":
            return proc(0, inner)
        if name == "cluster.py":
            return proc(0, clusters)
        if args[0] == "generate":
            if create_manifest:
                out = Path(args[args.index("--out") + 1])
                out.mkdir(parents=True)
                (out / "manifest.json").write_text(
                    json.dumps(MANIFEST), encoding="utf-8")
            return proc(0, MANIFEST)
        if args[0] == "regrade":
            return proc(regrade_code, regrade)
        raise AssertionError("unexpected args")

    return run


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

    def test_confirmed_pipeline_merges_events_and_writes_sanitized_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            inputs = self.inputs(root)
            collected = [event(1), event(2)]
            inner = [event(2), event(3, "lan-timeout", critical=True)]
            clusters = [{"kind": "jira-compact", "sessions": 2,
                         "priority": "candidate"}]
            calls = []
            runner = runner_factory(collected, inner, clusters, calls=calls)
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
            events = json.loads(
                (out / "events.json").read_text(encoding="utf-8"))
            self.assertEqual(events, [event(1), event(2),
                                      event(3, "lan-timeout", critical=True)])
            self.assertEqual(json.loads(
                (out / "regrade.json").read_text(encoding="utf-8")), REGRADE)
            self.assertEqual(json.loads(
                (out / "report.json").read_text(encoding="utf-8")), report)
            self.assertEqual(report["artifacts"]["events"], "events.json")
            self.assertEqual(report["artifacts"]["bundles"], "bundles")
            self.assertEqual(report["digests"]["events"], hashlib.sha256(
                (out / "events.json").read_bytes()).hexdigest())
            self.assertEqual(report["digests"]["manifest"], hashlib.sha256(
                (out / "bundles/manifest.json").read_bytes()).hexdigest())
            self.assertNotIn(str(out), json.dumps(report))
            self.assertNotIn(SENTINEL, self.read_tree(out))

    def test_cli_confirmed_prints_report_and_returns_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            inputs = self.inputs(root)
            runner = runner_factory([event(1)], [], [])
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(learn, "SCRIPT_DIR", fleet), \
                    patch.object(learn, "run_command", runner), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = learn.main([*inputs, "--out", str(out)])
            self.assertEqual(code, 0)
            self.assertEqual(stderr.getvalue(), "")
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["verdict"], "confirmed")
            self.assertEqual(json.loads(
                (out / "report.json").read_text(encoding="utf-8")), report)

    def test_cli_unconfirmed_returns_one_and_keeps_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            inputs = self.inputs(root)
            regrade = {"schema": learn.REGRADE_SCHEMA,
                       "verdict": "unconfirmed"}
            runner = runner_factory(
                [event(1)], [], [], regrade=regrade, regrade_code=1)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(learn, "SCRIPT_DIR", fleet), \
                    patch.object(learn, "run_command", runner), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = learn.main([*inputs, "--out", str(out)])
            self.assertEqual(code, 1)
            self.assertEqual(stderr.getvalue(), "")
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertEqual(report["stages"]["regrade"],
                             {"status": "unconfirmed"})
            self.assertTrue((out / "report.json").is_file())
            self.assertEqual(json.loads(
                (out / "regrade.json").read_text(encoding="utf-8")),
                regrade)

    def test_inner_non_event_json_is_preserved_without_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fleet = fleet_dir(root / "fleet")
            out = root / "run"
            inputs = self.inputs(root)
            inner = {"schema": "inner-summary/1", "counts": {"rows": 2}}
            runner = runner_factory([event(1)], inner, [])
            with patch.object(learn, "run_command", runner):
                report = learn.run_pipeline(inputs, out, fleet_dir=fleet)
            self.assertEqual(report["verdict"], "confirmed")
            self.assertEqual(report["stages"]["inner"]["events"], 0)
            self.assertEqual(json.loads(
                (out / "inner.json").read_text(encoding="utf-8")), inner)
            self.assertEqual(json.loads(
                (out / "events.json").read_text(encoding="utf-8")),
                [event(1)])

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

    def test_stage_failures_return_two_without_untrusted_diagnostics(self):
        cases = [
            ("collect-exit", {"collect.py": proc(2, SENTINEL, SENTINEL)},
             "stage collect failed"),
            ("collect-json", {"collect.py": proc(0, "{" + SENTINEL)},
             "stage collect failed"),
            ("collect-shape", {"collect.py": proc(
                0, [dict(event(1), **{SENTINEL: SENTINEL})])},
             "stage collect failed"),
            ("inner-exit", {"inner.py": proc(3, SENTINEL, SENTINEL)},
             "stage inner failed"),
            ("inner-shape", {"inner.py": proc(
                0, [{"session": sid(1), "private": SENTINEL}])},
             "stage inner failed"),
            ("cluster-exit", {"cluster.py": proc(2, SENTINEL, SENTINEL)},
             "stage cluster failed"),
            ("cluster-shape", {"cluster.py": proc(
                0, [{"kind": SENTINEL, "sessions": 1,
                     "priority": "observe", "extra": SENTINEL}])},
             "stage cluster failed"),
            ("generate-exit", {"candidate.py": proc(2, SENTINEL, SENTINEL)},
             "stage generate failed"),
            ("regrade-exit", {
                "collect.py": lambda args: proc(0, [event(1)]),
                "inner.py": lambda args: proc(0, []),
                "cluster.py": lambda args: proc(0, []),
                "candidate.py": lambda args: (
                    runner_factory([], [], [])(args=args, script="candidate.py")
                    if args[0] == "generate"
                    else proc(2, SENTINEL, SENTINEL)),
            }, "stage regrade failed"),
            ("regrade-mismatch", {
                "collect.py": lambda args: proc(0, [event(1)]),
                "inner.py": lambda args: proc(0, []),
                "cluster.py": lambda args: proc(0, []),
                "candidate.py": lambda args: (
                    runner_factory([], [], [])(args=args, script="candidate.py")
                    if args[0] == "generate"
                    else proc(0, {"schema": learn.REGRADE_SCHEMA,
                                  "verdict": "unconfirmed"})),
            }, "stage regrade failed"),
        ]
        generate_missing = {
            "collect.py": lambda args: proc(0, [event(1)]),
            "inner.py": lambda args: proc(0, []),
            "cluster.py": lambda args: proc(0, []),
            "candidate.py": lambda args: (
                proc(0, MANIFEST) if args[0] == "generate"
                else proc(0, REGRADE)),
        }
        cases.append(("generate-missing-output", generate_missing,
                      "stage generate failed"))

        for label, responses, expected in cases:
            with self.subTest(label=label), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fleet = fleet_dir(root / "fleet")
                out = root / "run"
                inputs = self.inputs(root)
                default = runner_factory([], [], [])

                def run(script, args, responses=responses, default=default):
                    name = Path(script).name
                    value = responses.get(name)
                    if value is None:
                        return default(script, args)
                    if isinstance(value, SimpleNamespace):
                        return value
                    if callable(value):
                        return value(args)
                    return value

                stdout, stderr = io.StringIO(), io.StringIO()
                with patch.object(learn, "SCRIPT_DIR", fleet), \
                        patch.object(learn, "run_command", run), \
                        contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr):
                    code = learn.main([*inputs, "--out", str(out)])
                self.assertEqual(code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn(expected, stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertNotIn(SENTINEL, stderr.getvalue())
                self.assertFalse((out / "report.json").exists())
                if out.exists():
                    self.assertNotIn(SENTINEL, self.read_tree(out))


if __name__ == "__main__":
    unittest.main()
