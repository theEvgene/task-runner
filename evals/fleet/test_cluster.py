import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import cluster


def record(session, kind, source="fleet", critical=False, regression=False):
    return {
        "session": session,
        "kind": kind,
        "source": source,
        "critical": critical,
        "regression": regression,
    }


class ClusterTests(unittest.TestCase):
    def test_groups_dedups_and_assigns_priorities(self):
        records = [
            record("s1", "observe"),
            record("s1", "observe"),
            record("s1", "candidate", source="other"),
            record("s1", "candidate"),
            record("s2", "candidate"),
            record("s1", "required"),
            record("s2", "required"),
            record("s3", "required"),
            record("s4", "required"),
            record("s1", "critical", critical=True),
            record("s2", "critical", critical=True),
            record("s3", "critical", critical=True),
            record("s1", "regression"),
            record("s2", "regression", regression=True),
            record("s4", "mixed-urgent", critical=False),
            record("s4", "mixed-urgent", critical=True),
        ]
        self.assertEqual(cluster.cluster(records), [
            {"kind": "candidate", "sessions": 2, "priority": "candidate"},
            {"kind": "critical", "sessions": 3, "priority": "urgent"},
            {"kind": "mixed-urgent", "sessions": 1, "priority": "urgent"},
            {"kind": "observe", "sessions": 1, "priority": "observe"},
            {"kind": "regression", "sessions": 2, "priority": "urgent"},
            {"kind": "required", "sessions": 4, "priority": "required"},
        ])

    def test_same_session_in_different_kinds_counts_once_per_kind(self):
        records = [record("s1", "a"), record("s1", "b"), record("s2", "b")]
        self.assertEqual(cluster.cluster(records), [
            {"kind": "a", "sessions": 1, "priority": "observe"},
            {"kind": "b", "sessions": 2, "priority": "candidate"},
        ])

    def test_empty_array(self):
        self.assertEqual(cluster.cluster([]), [])

    def test_rejects_invalid_records(self):
        invalid = [
            {},
            None,
            "record",
            [record("s1", "kind"), "not-an-object"],
            {"session": "s1", "kind": "k", "source": "s", "critical": False},
            dict(record("s1", "k"), extra=True),
            record("", "k"),
            record("   ", "k"),
            record("s1", "k", source=""),
            record("s1", "k", critical=0),
            record("s1", "k", regression="false"),
            dict(record("s1", "k"), session=1),
        ]
        for records in invalid:
            with self.subTest(records=records), self.assertRaises(ValueError):
                cluster.cluster(records)

    def test_rejects_non_array_input(self):
        for records in (None, {}, "[]", 1):
            with self.subTest(records=records), self.assertRaises(ValueError):
                cluster.cluster(records)

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(Path(cluster.__file__).resolve()), *map(str, args)],
            cwd=cwd, capture_output=True, text=True, timeout=15)

    def test_cli_success_with_relative_path(self):
        records = [record("s1", "k"), record("s2", "k"), record("s2", "k")]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "records.json"
            path.write_text(json.dumps(records), encoding="utf-8")
            result = self.run_cli("records.json", cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [
                {"kind": "k", "sessions": 2, "priority": "candidate"},
            ])

    def test_cli_rejects_bad_input_without_traceback(self):
        cases = [
            ("not-json", "{"),
            ("not-array", "{}"),
            ("duplicate-key", '[{"session":"s1","kind":"k","source":"s","critical":false,'
                             '"regression":false,"kind":"k2"}]'),
            ("missing-field", json.dumps([{"session": "s1"}])),
            ("bad-flag", json.dumps([record("s1", "k", critical=1)])),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for name, content in cases:
                path = Path(folder) / (name + ".json")
                path.write_text(content, encoding="utf-8")
                with self.subTest(name=name):
                    result = self.run_cli(path)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("Traceback", result.stderr)
            missing = self.run_cli(Path(folder) / "missing.json")
            self.assertEqual(missing.returncode, 2)
            self.assertNotIn("Traceback", missing.stderr)


if __name__ == "__main__":
    unittest.main()
