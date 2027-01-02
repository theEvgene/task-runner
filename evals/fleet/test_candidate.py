import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import candidate
import replay


def clusters():
    return [
        {"kind": "observe", "sessions": 1, "priority": "observe"},
        {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
        {"kind": "lan-timeout", "sessions": 4, "priority": "required"},
        {"kind": "missing-command", "sessions": 3, "priority": "urgent"},
    ]


def fixture(suite, case_id):
    rows = [row for row in replay.paired_cases(suite) if row[0] == case_id]
    return rows[0]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def row_for(report, case_id):
    return next(row for row in report["results"] if row["id"] == case_id)


class CandidateTests(unittest.TestCase):
    def test_generates_mapped_bundles_skips_observe_and_includes_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            manifest = candidate.generate_bundles(clusters(), output)
            self.assertEqual(manifest["schema"], candidate.SCHEMA)
            self.assertEqual(list(manifest["bundles"]), ["jira-compact", "lan-timeout"])
            skipped = {row["kind"]: row["reason"] for row in manifest["skipped"]}
            self.assertEqual(skipped, {
                "observe": "observe",
                "missing-command": "unmapped-kind",
            })
            expected_mapping = {
                "jira-compact": {
                    "argv/fields": ("argv", "fields"),
                    "holdout/read": ("holdout", "read"),
                },
                "lan-timeout": {
                    "argv/file": ("argv", "file"),
                    "holdout/files": ("holdout", "files"),
                },
            }
            after_context = replay.historical(argv=True, version=candidate.CONTEXT_AFTER)
            before_context = replay.historical(argv=True, version=candidate.CONTEXT_BEFORE)
            for kind, mapping in expected_mapping.items():
                folder = output / kind
                bundle = candidate.read_bundle(folder)
                self.assertEqual([case["key"] for case in bundle["cases"]], list(mapping))
                self.assertEqual(bundle["context"], after_context)
                provenance = bundle["provenance"]
                self.assertEqual(provenance["schema"], candidate.PROVENANCE_SCHEMA)
                self.assertEqual(provenance["cluster"], next(
                    row for row in clusters() if row["kind"] == kind))
                self.assertEqual(provenance["archived_context"]["files"], {
                    name: replay.digest(value) for name, value in after_context.items()})
                self.assertEqual(provenance["archived_context"]["before_files"], {
                    name: replay.digest(value) for name, value in before_context.items()})
                self.assertEqual(manifest["bundles"][kind]["cases"], list(mapping))
                self.assertEqual(manifest["bundles"][kind]["evidence"], "confirmed")
                for key, (suite, case_id) in mapping.items():
                    row = fixture(suite, case_id)
                    self.assertEqual(bundle["expected"][key], row[4])
                    self.assertEqual(bundle["tools"][key], {"help": row[3]})
                    case = next(case for case in bundle["cases"] if case["key"] == key)
                    self.assertEqual(case["source"], row[1])
                    self.assertEqual(case["request"], row[2])
                for name in (*candidate.BUNDLE_FILES, "evidence.json"):
                    self.assertTrue((folder / name).is_file(), name)
                self.assertTrue((folder / "context/skills/t-jira/SKILL.md").is_file())
                evidence = json.loads((folder / "evidence.json").read_text(encoding="utf-8"))
                self.assertEqual(evidence["verdict"], "confirmed")

    def test_bundle_is_editable_offline_and_regrades_its_own_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            candidate.generate_bundles([clusters()[1]], output)
            folder = output / "jira-compact"
            original = candidate.read_bundle(folder)
            context_file = folder / "context/argv.md"
            context_file.write_text(
                context_file.read_text(encoding="utf-8") + "EDITED-CONTEXT\n",
                encoding="utf-8")
            cases_path = folder / "cases.json"
            cases = json.loads(cases_path.read_text(encoding="utf-8"))
            cases[0]["request"] += " EDITED-REQUEST"
            write_json(cases_path, cases)
            tools_path = folder / "tools.json"
            tools = json.loads(tools_path.read_text(encoding="utf-8"))
            tools["argv/fields"]["help"] = "EDITED-TOOL"
            write_json(tools_path, tools)
            edited = candidate.read_bundle(folder)
            self.assertNotEqual(edited["digest"], original["digest"])
            self.assertIn("EDITED-CONTEXT", edited["context"]["argv.md"])
            self.assertIn("EDITED-REQUEST", edited["cases"][0]["request"])
            self.assertEqual(edited["cases"][0]["tool_reply"], "EDITED-TOOL")
            prompt = candidate.prompt(edited, "argv/fields")
            for marker in ("EDITED-CONTEXT", "EDITED-REQUEST", "EDITED-TOOL",
                           "Request:", "Tool reply:"):
                self.assertIn(marker, prompt)
            self.assertNotIn("# system.md", prompt)
            self.assertNotIn("EDITED-CONTEXT", replay.archived("argv.md"))
            expected_path = folder / "expected.json"
            expected = json.loads(expected_path.read_text(encoding="utf-8"))
            expected["holdout/read"] = ["t-jira", "read-fields", "--issue", "LEL-234"]
            write_json(expected_path, expected)
            self.assertEqual(candidate.regrade_bundles(output)["verdict"], "unconfirmed")

    def test_regrades_saved_before_after_with_real_grader(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            candidate.generate_bundles(clusters()[:3], output)
            calls = []
            real_run = replay.subprocess.run

            def spy(*args, **kwargs):
                command = args[0] if args else kwargs.get("args")
                calls.append(command)
                return real_run(*args, **kwargs)

            with patch("replay.subprocess.run", side_effect=spy):
                report = candidate.regrade_bundles(output)
            self.assertEqual(report["verdict"], "confirmed")
            self.assertEqual(set(report["bundles"]), {"jira-compact", "lan-timeout"})
            self.assertTrue(calls)
            for command in calls:
                self.assertNotIn("codex", str(command[0]).lower())
                self.assertIn("validate", command)
            cases = {
                (kind, case["key"]): case
                for kind, result in report["bundles"].items()
                for case in result["cases"]
            }
            self.assertEqual(len(cases), 4)
            for kind, key in (("jira-compact", "argv/fields"),
                              ("jira-compact", "holdout/read")):
                case = cases[(kind, key)]
                self.assertEqual(case["before"]["regraded"], "wrong")
                self.assertEqual(case["after"]["regraded"], "pass")
                self.assertEqual(case["before"]["unexpected_flags"], ["--compact"])
                self.assertEqual(case["before"]["missing_flags"], [])
            for kind, key in (("lan-timeout", "argv/file"),
                              ("lan-timeout", "holdout/files")):
                case = cases[(kind, key)]
                self.assertEqual(case["before"]["regraded"], "wrong")
                self.assertEqual(case["after"]["regraded"], "pass")
                self.assertEqual(case["before"]["unexpected_flags"],
                                 ["--artifact", "--timeout-seconds"])
                self.assertEqual(case["before"]["missing_flags"],
                                 ["--return-file", "--timeout"])

    def test_requires_specific_flag_defect_in_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            candidate.generate_bundles(clusters()[1:3], output)
            jira = candidate.read_bundle(output / "jira-compact")
            lan = candidate.read_bundle(output / "lan-timeout")
            base = candidate.load_evidence(replay.HERE)
            evidence = copy.deepcopy(base)
            row_for(evidence["argv"]["before"], "fields")["answers"] = [
                json.dumps(["t-jira", "read-fields", "--issue", "LEL-12",
                            "--fields", "summary,status", "--query", "LEL"])
            ]
            result = candidate.regrade_bundle(jira, evidence)
            self.assertEqual(result["cases"][0]["verdict"], "unconfirmed")
            self.assertEqual(result["cases"][0]["reason"],
                             "specific-flag-miss-absent")
            evidence = copy.deepcopy(base)
            row_for(evidence["argv"]["before"], "fields")["answers"] = [
                json.dumps(["t-jira", "read-fields", "--issue", "LEL-12",
                            "--fields", "status"])
            ]
            result = candidate.regrade_bundle(jira, evidence)
            self.assertEqual(result["cases"][0]["reason"],
                             "specific-flag-miss-absent")
            evidence = copy.deepcopy(base)
            row_for(evidence["argv"]["before"], "file")["answers"] = [
                json.dumps(["t-lan", "run", "--target", "primary",
                            "--command", "python report.py", "--timeout", "91",
                            "--return-file", "report.txt"])
            ]
            result = candidate.regrade_bundle(lan, evidence)
            self.assertEqual(result["cases"][0]["reason"],
                             "specific-flag-miss-absent")
            evidence = copy.deepcopy(base)
            row_for(evidence["argv"]["after"], "fields")["status"] = "wrong"
            row_for(evidence["argv"]["after"], "fields")["answers"] = [
                json.dumps(fixture("argv", "fields")[4] + ["--compact"])]
            result = candidate.regrade_bundle(jira, evidence)
            self.assertEqual(result["cases"][0]["verdict"], "unconfirmed")
            self.assertEqual(result["cases"][0]["reason"], "after-not-pass")

    def test_unknown_or_incomplete_evidence_is_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            candidate.generate_bundles([clusters()[1]], output)
            bundle = candidate.read_bundle(output / "jira-compact")
            base = candidate.load_evidence(replay.HERE)
            mutations = [
                (("argv", "before", "fields"), lambda row: row.update(status="unknown"),
                 "before-unknown-status"),
                (("argv", "after", "fields"), lambda row: row.update(status="incomplete"),
                 "after-incomplete-status"),
                (("argv", "after", "fields"), lambda row: row.update(exit=1),
                 "after-incomplete-grade"),
                (("argv", "after", "fields"), lambda row: row.pop("answers"),
                 "after-incomplete-answer"),
                (("argv", "after", "fields"), lambda row: row.update(id="missing"),
                 "after-missing-row"),
            ]
            for (suite, arm, case_id), mutate, reason in mutations:
                with self.subTest(reason=reason):
                    evidence = copy.deepcopy(base)
                    mutate(row_for(evidence[suite][arm], case_id))
                    result = candidate.regrade_bundle(bundle, evidence)
                    self.assertEqual(result["verdict"], "unconfirmed")
                    self.assertEqual(result["cases"][0]["reason"], reason)

    def test_cli_generate_regrade_and_preflight_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cluster_file = root / "clusters.json"
            write_json(cluster_file, clusters()[:3])
            output = root / "bundles"
            generated = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "generate", str(cluster_file), "--out", str(output)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            self.assertEqual(json.loads(generated.stdout)["schema"], candidate.SCHEMA)
            regraded = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "regrade", str(output)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(regraded.returncode, 0, regraded.stderr)
            self.assertEqual(json.loads(regraded.stdout)["verdict"], "confirmed")

            evidence_dir = root / "evidence"
            evidence_dir.mkdir()
            for name in ("argv-before.json", "argv-after.json",
                         "holdout-before.json", "holdout-after.json"):
                shutil.copy(replay.HERE / name, evidence_dir / name)
            report_path = evidence_dir / "argv-before.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            row_for(report, "fields")["status"] = "unknown"
            write_json(report_path, report)
            unknown = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "regrade", str(output), "--evidence-dir", str(evidence_dir)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(unknown.returncode, 1, unknown.stderr)
            data = json.loads(unknown.stdout)
            self.assertEqual(data["verdict"], "unconfirmed")
            self.assertEqual(
                data["bundles"]["jira-compact"]["cases"][0]["reason"],
                "before-unknown-status")

            stdin_out = root / "stdin-bundles"
            piped = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "generate", "-", "--out", str(stdin_out)],
                input=json.dumps(clusters()[1:2]), capture_output=True,
                text=True, timeout=60)
            self.assertEqual(piped.returncode, 0, piped.stderr)
            self.assertTrue((stdin_out / "jira-compact" / "cases.json").is_file())

            bad_file = root / "bad.json"
            bad_file.write_text("{", encoding="utf-8")
            bad = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "generate", str(bad_file), "--out", str(root / "never")],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(bad.stdout, "")
            self.assertNotIn("Traceback", bad.stderr)
            self.assertFalse((root / "never").exists())

            existing = root / "existing"
            existing.mkdir()
            (existing / "keep.txt").write_text("keep", encoding="utf-8")
            collision = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "generate", str(cluster_file), "--out", str(existing)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(collision.returncode, 2)
            self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "keep")

            empty_evidence = root / "empty-evidence"
            empty_evidence.mkdir()
            missing = subprocess.run(
                [sys.executable, str(Path(candidate.__file__).resolve()),
                 "regrade", str(output), "--evidence-dir", str(empty_evidence)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(missing.returncode, 2)
            self.assertNotIn("Traceback", missing.stderr)

    def test_evidence_hashes_and_mixed_unknown_are_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate.generate_bundles([clusters()[1]], root / "jira")
            bundle = candidate.read_bundle(root / "jira/jira-compact")
            base = candidate.load_evidence(replay.HERE)
            mutations = (
                ("cases", lambda e: e["holdout"]["after"].update(cases="0" * 64),
                 "evidence-cases-mismatch"),
                ("context", lambda e: e["argv"]["before"]["context"].update(
                    {"system.md": "0" * 64}), "evidence-context-mismatch"),
            )
            for name, mutate, reason in mutations:
                with self.subTest(name=name):
                    evidence = copy.deepcopy(base)
                    mutate(evidence)
                    with patch("replay.grade", side_effect=AssertionError("graded")), \
                            patch("replay.subprocess.run", side_effect=AssertionError("called")):
                        result = candidate.regrade_bundle(bundle, evidence)
                    self.assertEqual((result["verdict"], result["reason"]),
                                     ("unconfirmed", reason))
                    self.assertEqual({c["reason"] for c in result["cases"]}, {reason})
            mixed = root / "mixed"
            candidate.generate_bundles([clusters()[1], clusters()[3]], mixed)
            report = candidate.regrade_bundles(mixed)
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertEqual(report["bundles"]["jira-compact"]["verdict"], "confirmed")
            self.assertIn("unmapped-cluster:missing-command", report["issues"])

    def test_specific_defect_requires_matching_command_and_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "bundles"
            candidate.generate_bundles(clusters()[1:3], output)
            jira = candidate.read_bundle(output / "jira-compact")
            lan = candidate.read_bundle(output / "lan-timeout")
            base = candidate.load_evidence(replay.HERE)
            cases = (
                ("wrong-command", jira, "argv", "fields",
                 ["t-lan", "run", "--compact"], "wrong-command"),
                ("missing-flag", jira, "argv", "fields",
                 ["t-jira", "read-fields", "--issue", "LEL-12"],
                 "specific-flag-miss-absent"),
                ("artifact-only", lan, "argv", "file",
                 fixture("argv", "file")[4] + ["--artifact", "extra.txt"],
                 "specific-flag-miss-absent"),
            )
            for name, bundle, suite, case_id, answer, reason in cases:
                with self.subTest(name=name):
                    evidence = copy.deepcopy(base)
                    row_for(evidence[suite]["before"], case_id)["answers"] = [
                        json.dumps(answer)]
                    result = candidate.regrade_bundle(bundle, evidence)
                    self.assertEqual(result["verdict"], "unconfirmed")
                    case = result["cases"][0]
                    self.assertEqual((case["verdict"], case["reason"]),
                                     ("unconfirmed", reason))

    def test_flags_in_value_slots_are_not_option_defects(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "bundles"
            candidate.generate_bundles(clusters()[1:3], output)
            jira = candidate.read_bundle(output / "jira-compact")
            lan = candidate.read_bundle(output / "lan-timeout")
            base = candidate.load_evidence(replay.HERE)
            self.assertEqual(
                candidate._flags(["t-jira", "read-fields", "--issue", "--compact"]),
                {"--issue"})
            cases = (
                (jira, "argv", "fields",
                 ["t-jira", "read-fields", "--issue", "--compact",
                  "--fields", "summary,status"]),
                (lan, "argv", "file",
                 ["t-lan", "run", "--target", "primary",
                  "--command", "python report.py", "--timeout",
                  "--timeout-seconds", "--return-file", "report.txt"]),
            )
            for bundle, suite, case_id, answer in cases:
                with self.subTest(case_id=case_id):
                    evidence = copy.deepcopy(base)
                    row_for(evidence[suite]["before"], case_id)["answers"] = [
                        json.dumps(answer)]
                    result = candidate.regrade_bundle(bundle, evidence)
                    case = result["cases"][0]
                    self.assertEqual(result["verdict"], "unconfirmed")
                    self.assertEqual(case["reason"], "specific-flag-miss-absent")
                    self.assertEqual(case["before"]["unexpected_flags"], [])

    def test_cluster_validation(self):
        valid = [{"kind": "jira-compact", "sessions": 2, "priority": "candidate"}]
        self.assertEqual(candidate.validate_clusters(valid), valid)
        invalid = [
            None, {}, "[]",
            [{"kind": "jira-compact", "sessions": 2}],
            [{**valid[0], "extra": True}],
            [{**valid[0], "kind": ""}],
            [{**valid[0], "kind": " jira-compact"}],
            [{**valid[0], "sessions": True}],
            [{**valid[0], "sessions": 0}],
            [{**valid[0], "priority": "later"}],
            [valid[0], valid[0]],
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                candidate.validate_clusters(value)


if __name__ == "__main__":
    unittest.main()
