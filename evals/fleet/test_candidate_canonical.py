import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import candidate
import replay


def clusters():
    return [
        {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
        {"kind": "lan-timeout", "sessions": 4, "priority": "required"},
    ]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


class CandidateCanonicalTests(unittest.TestCase):
    def test_canonical_inputs_and_manifest_must_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidate.generate_bundles(clusters()[:1], root / "base")

            def check(name, mutate, reason):
                out = root / name
                shutil.copytree(root / "base", out)
                mutate(out)
                with patch("replay.grade", side_effect=AssertionError("graded")), \
                        patch("replay.subprocess.run", side_effect=AssertionError("called")):
                    report = candidate.regrade_bundles(out)
                self.assertEqual(report["verdict"], "unconfirmed")
                self.assertEqual(report["bundles"]["jira-compact"]["reason"], reason)

            def json_edit(path, change):
                value = candidate.load_json(path)
                change(value)
                write_json(path, value)

            def context(out):
                path = out / "jira-compact/context/system.md"
                path.write_text(path.read_text(encoding="utf-8") + "X\n", encoding="utf-8")

            def expected(out):
                json_edit(out / "jira-compact/expected.json",
                          lambda value: value["argv/fields"].append("--compact"))

            def missing_case(out):
                def drop_cases(value):
                    value[:] = [c for c in value if c["key"] != "holdout/read"]
                json_edit(out / "jira-compact/cases.json", drop_cases)
                for name in ("expected.json", "tools.json"):
                    json_edit(out / "jira-compact" / name,
                              lambda value: value.pop("holdout/read"))

            def manifest(change):
                return lambda out: json_edit(out / "manifest.json", change)

            def cluster(value):
                value["clusters"][0]["sessions"] = 99
                value["clusters_digest"] = replay.digest(value["clusters"])

            for name, mutate, reason in (
                ("context", context, "context-mismatch"),
                ("expected", expected, "expected-mismatch"),
                ("cases", missing_case, "cases-mismatch"),
                ("path", manifest(lambda m: m["bundles"]["jira-compact"].update(
                    path="lan-timeout")), "manifest-path-mismatch"),
                ("manifest-cases", manifest(lambda m: m["bundles"]["jira-compact"].update(
                    cases=["argv/fields"])), "manifest-cases-mismatch"),
                ("cluster", manifest(cluster), "cluster-mismatch"),
            ):
                with self.subTest(name=name):
                    check(name, mutate, reason)

    def test_reordered_context_and_provenance_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base"
            candidate.generate_bundles(clusters()[:1], base)
            original = candidate.read_bundle(base / "jira-compact")
            cases = ("provenance-order", "context-order", "evidence-order")
            for name in cases:
                out = root / name
                shutil.copytree(base, out)
                reason = {
                    "provenance-order": "provenance-mismatch",
                    "context-order": "context-mismatch",
                    "evidence-order": "evidence-context-mismatch",
                }[name]
                if name == "provenance-order":
                    path = out / "jira-compact/provenance.json"
                    value = candidate.load_json(path)
                    for key in ("files", "before_files"):
                        items = value["archived_context"][key]
                        value["archived_context"][key] = dict(reversed(list(items.items())))
                    write_json(path, value)
                    reordered = candidate.read_bundle(out / "jira-compact")
                    self.assertEqual(reordered["digest"], original["digest"])
                    bundle = reordered
                    evidence = candidate.load_evidence()
                elif name == "context-order":
                    bundle = candidate.read_bundle(out / "jira-compact")
                    bundle["context"] = dict(reversed(list(bundle["context"].items())))
                    evidence = candidate.load_evidence()
                else:
                    bundle = candidate.read_bundle(out / "jira-compact")
                    evidence = copy.deepcopy(candidate.load_evidence())
                    for suite in candidate.SUITES:
                        for arm in ("before", "after"):
                            report = evidence[suite][arm]
                            report["context"] = dict(reversed(list(report["context"].items())))
                with self.subTest(name=name), \
                        patch("replay.grade", side_effect=AssertionError("graded")), \
                        patch("replay.subprocess.run", side_effect=AssertionError("called")):
                    result = candidate.regrade_bundle(bundle, evidence)
                self.assertEqual(result["verdict"], "unconfirmed")
                self.assertEqual(result["reason"], reason)


if __name__ == "__main__":
    unittest.main()
