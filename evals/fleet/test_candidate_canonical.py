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


if __name__ == "__main__":
    unittest.main()
