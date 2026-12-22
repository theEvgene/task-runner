"""Fast offline preflight diagnostics and first/second-click start behavior."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))
import worker_operator as op  # noqa: E402
import reasons  # noqa: E402


class ProcessBoundary:
    def __init__(self):
        self.live = {}
        self.spawned = []

    def inspect(self, state, role, spec, revision):
        key = (state, role)
        if key not in self.live:
            return "absent", None
        pid, recorded, head = self.live[key]
        if recorded != spec or head != revision:
            raise op.Refused("role-identity-mismatch")
        return "running", pid

    def start(self, state, role, spec, cwd, revision):
        status, pid = self.inspect(state, role, spec, revision)
        if status == "running":
            return {"state": "already-running", "pid": pid}
        pid = 10000 + len(self.spawned)
        self.live[(state, role)] = (pid, copy.deepcopy(spec), revision)
        self.spawned.append((state, role, spec, cwd))
        return {"state": "started", "pid": pid}


class PreflightTests(unittest.TestCase):
    SECRET = "fixture-secret-pw-9z"

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="operator-preflight-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        scripts = self.checkout / "scripts" / "lenovo_worker"
        scripts.mkdir(parents=True)
        for name in ("worker.py", "cleaner.py"):
            (scripts / name).write_text("# fixture\n", encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD")
        self.share = self.root / "share"
        self.share.mkdir()
        self.pw = self.root / "pw.txt"
        self.pw.write_text(self.SECRET + "\n", encoding="utf-8")
        self.raw = {"schema": "lenovo-worker-queues/1", "sharedDir": str(self.share),
                    "trashDir": str(self.root / "trash"),
                    "smb": {"fixtureLocalDir": str(self.share),
                            "passwordFile": str(self.pw)},
                    "queues": {}}
        for name in ("primary", "secondary"):
            queue = self.share / name
            (queue / "jobs").mkdir(parents=True)
            (queue / "results").mkdir()
            key = self.root / (name + ".key")
            key.write_bytes(os.urandom(32))
            self.raw["queues"][name] = {"queueDir": str(queue), "keyFile": str(key),
                                        "stateDir": str(self.root / (name + "-state"))}
        self.config = self.root / "worker.json"
        self.backend = ProcessBoundary()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.checkout), *args],
                                       text=True, stderr=subprocess.PIPE).strip()

    def marker(self):
        path = self.root / "rollout-fixture.receipt.json"
        row = {"schema": "two-host-rollout-host/1", "verdict": "updated",
               "checkout": str(self.checkout), "head": self.head, "targetSha": self.head,
               "branch": "main", "clean": True}
        path.write_text(json.dumps(row), encoding="utf-8")
        self.raw["rolloutMarker"] = str(path)
        return path

    def execute(self):
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        return op.execute("start", self.config, checkout=self.checkout, backend=self.backend)

    def assert_safe(self, receipt):
        blob = json.dumps(receipt)
        for needle in (self.SECRET, "HOST", "private", "Users", "C:\\\\"):
            self.assertNotIn(needle, blob, receipt)

    def test_real_prepare_failures_keep_concrete_safe_reason_and_detail(self):
        cases = []

        raw = copy.deepcopy(self.raw)
        raw["sharedDir"] = str(self.root / "missing-share")
        cases.append(("shared dir absent", raw, "shared-dir-invalid", None))

        raw = copy.deepcopy(self.raw)
        cases.append(("results missing", raw, "queue-missing", None))

        raw = copy.deepcopy(self.raw)
        raw["smb"]["fixtureRequirePassword"] = "different-password"
        cases.append(("auth refused", raw, "smb-auth-refused", None))

        raw = copy.deepcopy(self.raw)
        cases.append(("probe timeout", raw, "smb-share-unconfirmed",
                      subprocess.TimeoutExpired(["powershell"], 120)))

        raw = copy.deepcopy(self.raw)
        raw["smb"]["fixtureRequirePassword"] = self.SECRET
        error = OSError(13, f"Access denied for {self.SECRET} at \\\\HOST\\private")
        cases.append(("probe os error", raw, "smb-share-unconfirmed", error))

        raw = copy.deepcopy(self.raw)
        diagnostic = {
            "shareStatus": "MAP-FAILED", "shareVisible": False,
            "shareDetail": "MAP-FAILED:Access is denied \\\\HOST\\private",
            "shareDiagnostic": {"stage": "map", "errorType": "map-failed",
                                "win32Code": 53, "exitCode": 11,
                                "detail": "The network path was not found"}}
        cases.append(("probe diagnostic", raw, "smb-share-unconfirmed", diagnostic))

        for label, raw, expected_reason, outcome in cases:
            with self.subTest(label=label):
                results = self.share / "primary" / "results"
                results.mkdir(exist_ok=True)
                if label == "results missing":
                    results.rmdir()
                self.raw = copy.deepcopy(raw)
                self.backend = ProcessBoundary()
                if outcome is None:
                    receipt, code = self.execute()
                elif isinstance(outcome, dict):
                    with patch.object(op.launch.share_probe, "connect_share",
                                      return_value=outcome):
                        receipt, code = self.execute()
                else:
                    with patch.object(op.launch.share_probe, "connect_share",
                                      side_effect=outcome):
                        receipt, code = self.execute()
                self.assertEqual(code, 2, receipt)
                self.assertEqual(receipt["reason"], expected_reason, receipt)
                self.assertNotEqual(receipt["reason"], "operation-unavailable")
                self.assertTrue(receipt["detail"], receipt)
                self.assertEqual(self.backend.spawned, [])
                self.assert_safe(receipt)
                if label == "probe timeout":
                    self.assertIn("timed out", receipt["detail"])
                if label == "probe diagnostic":
                    self.assertIn("win32Code=53", receipt["detail"])
                    self.assertIn("The network path was not found", receipt["detail"])

    def test_public_reason_and_detail_are_concrete_and_path_free(self):
        cases = (
            (reasons.Refusal("smb-auth-refused", "bad at \\\\HOST\\private"),
             "smb-auth-refused"),
            (subprocess.TimeoutExpired(["powershell"], 120), "operation-timeout"),
            (FileNotFoundError("missing"), "path-unavailable"),
            (PermissionError("denied"), "access-denied"),
            (OSError("boom"), "filesystem-unavailable"),
            (RuntimeError("boom"), "operation-failed"),
            (ValueError("bad"), "input-invalid"),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(op.public_reason(error), expected)
                self.assertNotEqual(op.public_reason(error), "operation-unavailable")
        detail = op.public_detail(OSError(f"denied {self.SECRET} at \\\\HOST\\private"),
                                  (self.SECRET,))
        self.assertNotIn(self.SECRET, detail)
        self.assertNotIn("HOST", detail)
        self.assertNotIn("private", detail)
        self.assertIn("<redacted-secret>", detail)
        self.assertIn("<redacted-path>", detail)

    def test_first_click_establishes_share_and_second_click_is_idempotent(self):
        self.marker()
        staged = self.root / "staged-share"
        self.share.rename(staged)
        calls = []

        def connect(smb):
            calls.append(dict(smb))
            if not self.share.exists():
                staged.rename(self.share)
            return {"shareStatus": "MAPPED", "shareVisible": True}

        with patch.object(op.launch.share_probe, "connect_share", side_effect=connect):
            first, first_code = self.execute()
            second, second_code = self.execute()
        self.assertEqual((first["outcome"], first_code), ("ready", 0), first)
        self.assertEqual((second["outcome"], second_code), ("ready", 0), second)
        self.assertEqual(first["revision"]["head"], self.head)
        self.assertEqual(first["revision"]["rolloutMarker"], "verified")
        self.assertEqual(second["revision"]["rolloutMarker"], "verified")
        self.assertEqual(len(self.backend.spawned), 3)
        self.assertTrue(calls)
        first_rows = {(r["queue"], r["role"]): r for r in first["roles"]}
        second_rows = {(r["queue"], r["role"]): r for r in second["roles"]}
        for key, row in first_rows.items():
            self.assertEqual(second_rows[key].get("pid"), row.get("pid"), key)
            self.assertIn(second_rows[key]["state"], ("already-running", "shared"), key)
        self.assertEqual(second_rows["secondary", "cleaner"]["ownerQueue"], "primary")
        workers = [row for row in self.backend.spawned if row[1] == "worker"]
        self.assertEqual(len(workers), 2)
        for state, _, spec, cwd in workers:
            name = state.name.removesuffix("-state")
            queue = self.raw["queues"][name]
            self.assertEqual(spec["binding"]["queue"], queue["queueDir"])
            self.assertEqual(spec["binding"]["key_file"], queue["keyFile"])
            self.assertIn(queue["queueDir"], spec["command"])
            self.assertIn(queue["keyFile"], spec["command"])
            self.assertEqual(cwd, self.checkout)


if __name__ == "__main__":
    unittest.main()
