import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import cluster


def sid(number):
    return f"{number:064x}"


def record(session, kind="generic", source="codex", critical=False, regression=False):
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
            record(sid(1), "generic"),
            record(sid(1), "generic", source="t3"),
            record(sid(1), "jira-compact", source="review"),
            record(sid(1), "jira-compact"),
            record(sid(2), "jira-compact"),
            record(sid(1), "lan-timeout"),
            record(sid(2), "lan-timeout"),
            record(sid(3), "lan-timeout"),
            record(sid(3), "lan-timeout", source="journal"),
            record(sid(4), "missing-command", critical=True),
        ]
        self.assertEqual(cluster.cluster(records), [
            {"kind": "generic", "sessions": 1, "priority": "observe"},
            {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 3, "priority": "required"},
            {"kind": "missing-command", "sessions": 1, "priority": "urgent"},
        ])

    def test_regression_makes_cluster_urgent(self):
        records = [
            record(sid(1)),
            record(sid(1), source="user"),
            record(sid(2), source="user", regression=True),
        ]
        self.assertEqual(cluster.cluster(records), [
            {"kind": "generic", "sessions": 2, "priority": "urgent"},
        ])

    def test_same_session_in_different_kinds_counts_once_per_kind(self):
        records = [
            record(sid(1), "generic"),
            record(sid(1), "jira-compact"),
            record(sid(2), "jira-compact"),
        ]
        self.assertEqual(cluster.cluster(records), [
            {"kind": "generic", "sessions": 1, "priority": "observe"},
            {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
        ])

    def test_empty_array(self):
        self.assertEqual(cluster.cluster([]), [])

    def test_rejects_invalid_records(self):
        invalid = [
            {},
            None,
            "record",
            [record(sid(1)), "not-an-object"],
            {"session": sid(1), "kind": "generic", "source": "codex", "critical": False},
            dict(record(sid(1)), extra=True),
            record(sid(1), "private-text"),
            record(sid(1), "generic", source="unknown"),
            record("s1"),
            record("A" * 64),
            record("a" * 63),
            record("a" * 65),
            record("g" * 64),
            record("a" * 63 + "\n"),
            record(1),
            record(sid(1), kind=None),
            record(sid(1), source=None),
            record(sid(1), critical=0),
            record(sid(1), regression="false"),
            record(sid(1), critical=1),
        ]
        for records in invalid:
            with self.subTest(records=records), self.assertRaises(ValueError):
                cluster.cluster(records)

    def test_diagnostics_do_not_echo_untrusted_data(self):
        sentinel = "private-sentinel"
        cases = [
            dict(record(sid(1)), **{sentinel: sentinel}),
            record(sid(1), sentinel),
            record(sid(1), source=sentinel),
            record(sentinel),
            record(sid(1), critical=sentinel),
            record(sid(1), regression=sentinel),
        ]
        for records in cases:
            with self.subTest(records=records):
                with self.assertRaises(ValueError) as caught:
                    cluster.cluster(records)
                self.assertNotIn(sentinel, str(caught.exception))

    def test_rejects_non_array_input(self):
        for records in (None, {}, "[]", 1):
            with self.subTest(records=records), self.assertRaises(ValueError):
                cluster.cluster(records)

    def run_cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(Path(cluster.__file__).resolve()), *map(str, args)],
            cwd=cwd, capture_output=True, text=True, timeout=15)

    def test_cli_success_with_relative_path(self):
        records = [
            record(sid(1), "jira-compact"),
            record(sid(2), "jira-compact"),
            record(sid(2), "jira-compact"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "records.json"
            path.write_text(json.dumps(records), encoding="utf-8")
            result = self.run_cli("records.json", cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [
                {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
            ])

    def test_cli_rejects_bad_input_without_echo_or_traceback(self):
        sentinel = "private-sentinel"
        cases = [
            ("not-json", "{", None),
            ("not-array", "{}", None),
            ("duplicate-key",
             '[{"session":"' + sid(1) + '","kind":"generic","source":"codex",'
             '"critical":false,"regression":false,"' + sentinel + '":"' + sentinel
             + '","' + sentinel + '":"other"}]', sentinel),
            ("missing-field", json.dumps([{"session": sid(1)}]), None),
            ("unknown-kind", json.dumps([record(sid(1), sentinel)]), sentinel),
            ("unknown-source", json.dumps([record(sid(1), source=sentinel)]), sentinel),
            ("invalid-session", json.dumps([record("S" * 64)]), "SSSS"),
            ("extra-field", json.dumps([dict(record(sid(1)), **{sentinel: sentinel})]), sentinel),
            ("bad-flag", json.dumps([record(sid(1), critical=1)]), None),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for name, content, forbidden in cases:
                path = Path(folder) / (name + ".json")
                path.write_text(content, encoding="utf-8")
                with self.subTest(name=name):
                    result = self.run_cli(path)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("Traceback", result.stderr)
                    if forbidden:
                        self.assertNotIn(forbidden, result.stderr)
            missing = self.run_cli(Path(folder) / "missing.json")
            self.assertEqual(missing.returncode, 2)
            self.assertNotIn("Traceback", missing.stderr)


if __name__ == "__main__":
    unittest.main()
