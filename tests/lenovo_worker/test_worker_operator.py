"""Offline operator fixtures: real config, Git, launcher preflight and queue.

Only the Windows process boundary is doubled in this file. Native job-object
ownership and descendant cleanup are tested separately on Windows.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import hashlib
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
import worker_operator as op
import operator_windows as ow
from operator_config import Refused, normalized
import lan_bridge


class ProcessBoundary:
    def __init__(self):
        self.live = {}
        self.spawned = []
        self.stopped = []
        self.foreign = set()

    def inspect(self, state, role, spec, revision):
        key = (state, role)
        if key in self.foreign:
            raise Refused("foreign-command")
        if key not in self.live:
            return "absent", None
        pid, recorded, head = self.live[key]
        if recorded != spec or head != revision:
            raise Refused("role-identity-mismatch")
        return "running", pid

    def start(self, state, role, spec, cwd, revision):
        key = (state, role)
        status, pid = self.inspect(state, role, spec, revision)
        if status == "running":
            return {"state": "already-running", "pid": pid}
        pid = 10000 + len(self.spawned)
        self.live[key] = (pid, copy.deepcopy(spec), revision)
        self.spawned.append((state, role, spec, cwd))
        return {"state": "started", "pid": pid}

    def stop(self, state, role, spec):
        key = (state, role)
        if key in self.foreign:
            raise Refused("foreign-command")
        if key not in self.live:
            return {"state": "not-recorded", "killedPids": []}
        pid, recorded, _ = self.live[key]
        if recorded != spec:
            raise Refused("role-identity-mismatch")
        del self.live[key]
        self.stopped.append(key)
        return {"state": "stopped", "pid": pid, "killedPids": [pid]}


class OperatorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="operator-220-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.scripts = self.checkout / "scripts" / "lenovo_worker"
        self.scripts.mkdir(parents=True)
        for name in ("worker.py", "cleaner.py"):
            (self.scripts / name).write_text("# process-boundary fixture\n", encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD")
        self.share = self.root / "share"
        self.share.mkdir()
        self.raw = {"schema": "lenovo-worker-queues/1", "sharedDir": str(self.share),
                    "trashDir": str(self.root / "trash"),
                    "smb": {"fixtureLocalDir": str(self.share)}, "queues": {}}
        for name in ("primary", "secondary"):
            queue = self.share / name
            (queue / "jobs").mkdir(parents=True)
            (queue / "results").mkdir()
            (queue / "claims").mkdir()
            key = self.root / (name + ".key")
            key.write_bytes(os.urandom(32))
            self.raw["queues"][name] = {"queueDir": str(queue), "keyFile": str(key),
                                       "stateDir": str(self.root / (name + "-state"))}
        self.config = self.root / "worker.json"
        self.backend = ProcessBoundary()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.checkout), *args],
                                       text=True, stderr=subprocess.PIPE).strip()

    def execute(self, intent="start"):
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")
        return op.execute(intent, self.config, checkout=self.checkout, backend=self.backend)

    def marker(self, **overrides):
        path = self.root / "rollout-fixture.receipt.json"
        row = {"schema": "two-host-rollout-host/1", "verdict": "updated",
               "checkout": str(self.checkout), "head": self.head, "targetSha": self.head,
               "branch": "main", "clean": True, **overrides}
        path.write_text(json.dumps(row), encoding="utf-8")
        self.raw["rolloutMarker"] = str(path)
        return path

    def test_dual_queue_start_reuses_shared_cleaner_and_is_idempotent(self):
        self.marker()
        first, code = self.execute()
        self.assertEqual((first["outcome"], code), ("ready", 0), first)
        self.assertEqual(first["revision"]["head"], self.head)
        self.assertEqual(first["revision"]["rolloutMarker"], "verified")
        self.assertEqual(len(self.backend.spawned), 3)
        rows = {(r["queue"], r["role"]): r for r in first["roles"]}
        self.assertEqual(rows["secondary", "cleaner"]["ownerQueue"], "primary")
        workers = [row for row in self.backend.spawned if row[1] == "worker"]
        self.assertEqual(len(workers), 2)
        for state, _, spec, cwd in workers:
            self.assertEqual(Path(spec["command"][1]), self.scripts / "worker.py")
            self.assertEqual(cwd, self.checkout)
            name = state.name.removesuffix("-state")
            self.assertIn(self.raw["queues"][name]["queueDir"], spec["command"])
            self.assertIn(self.raw["queues"][name]["keyFile"], spec["command"])
        second, code = self.execute()
        self.assertEqual(code, 0, second)
        self.assertEqual(len(self.backend.spawned), 3)
        self.assertTrue(all(r["state"] in ("already-running", "shared") for r in second["roles"]))

    def test_single_queue_legacy_config_uses_own_checkout(self):
        legacy = self.raw["queues"]["primary"]
        self.raw = {k: v for k, v in self.raw.items() if k not in ("schema", "queues")}
        self.raw.update(legacy, workerDir=str(self.root / "stale-checkout"), workerPoll=0.5)
        first, code = self.execute()
        self.assertEqual(code, 0, first)
        self.assertEqual(len(self.backend.spawned), 2)
        self.assertTrue(all(Path(r[2]["command"][1]).parent == self.scripts for r in self.backend.spawned))
        result, code = self.execute("stop")
        self.assertEqual((result["outcome"], code), ("stopped", 0), result)

    def test_stale_marker_and_detached_checkout_refuse_before_spawn(self):
        self.marker(targetSha="0" * 40)
        receipt, code = self.execute()
        self.assertEqual((receipt["reason"], code), ("rollout-stale", 2))
        self.assertEqual(self.backend.spawned, [])
        self.marker()
        self.git("checkout", "--detach", "-q", self.head)
        receipt, code = self.execute()
        self.assertEqual((receipt["reason"], code), ("checkout-detached-or-unverified", 2))
        self.assertEqual(self.backend.spawned, [])

    def test_automatic_existing_rollout_receipt_is_checked(self):
        self.marker(branch="other")
        self.raw.pop("rolloutMarker")
        receipt, code = self.execute()
        self.assertEqual((receipt["reason"], code), ("rollout-stale", 2))
        self.assertEqual(self.backend.spawned, [])

    def test_all_queues_preflight_before_any_spawn(self):
        Path(self.raw["queues"]["secondary"]["keyFile"]).write_bytes(b"bad")
        receipt, code = self.execute()
        self.assertEqual(code, 2, receipt)
        self.assertEqual(self.backend.spawned, [])

    def test_duplicate_queue_key_and_state_are_refused(self):
        original = dict(self.raw["queues"]["secondary"])
        for field in ("queueDir", "keyFile", "stateDir"):
            with self.subTest(field=field):
                self.raw["queues"]["secondary"] = {**original, field: self.raw["queues"]["primary"][field]}
                receipt, code = self.execute()
                self.assertEqual((receipt["reason"], code), ("queues-not-independent", 2))
                self.assertEqual(self.backend.spawned, [])

    def test_ambiguous_second_role_prevents_first_start(self):
        key = (Path(self.raw["queues"]["secondary"]["stateDir"]), "worker")
        self.backend.foreign.add(key)
        receipt, code = self.execute()
        self.assertEqual((receipt["reason"], code), ("foreign-command", 2))
        self.assertEqual(self.backend.spawned, [])

    def make_claim(self, name):
        c = self.raw["queues"][name]
        queue, key = Path(c["queueDir"]), Path(c["keyFile"]).read_bytes()
        job_id = os.urandom(16).hex()
        payload = lan_bridge.build_job_payload(job_id, "fixture only", str(self.root))
        sealed = lan_bridge.seal(payload, key)
        lan_bridge.publish(str(queue / "jobs"), job_id, sealed)
        claim = {"schema": "lenovo-job-claim/1", "kind": "claim", "id": job_id,
                 "owner": {"instance": "fixture", "pid": 12345}, "generation": "a" * 32,
                 "state": "owned-unknown-until-signed-result", "resources": [],
                 "job_envelope_sha256": hashlib.sha256(sealed).hexdigest()}
        lan_bridge.publish(str(queue / "claims"), job_id, lan_bridge.seal(claim, key))
        return job_id

    def queue_bytes(self):
        return {str(p.relative_to(self.share)): p.read_bytes()
                for p in self.share.rglob("*") if p.is_file()}

    def test_force_stop_reports_claims_and_never_mutates_queue(self):
        self.assertEqual(self.execute()[1], 0)
        pending = {name: self.make_claim(name) for name in self.raw["queues"]}
        before = self.queue_bytes()
        # Stop neither connects the share nor checks the revision marker.
        self.marker(targetSha="0" * 40)
        with patch.object(op.launch, "prepare", side_effect=AssertionError("not a stop dependency")):
            receipt, code = self.execute("stop")
        self.assertEqual((receipt["outcome"], code), ("stopped", 0), receipt)
        self.assertEqual(len(self.backend.stopped), 3)
        self.assertEqual(self.backend.live, {})
        self.assertEqual({q["queue"]: q["ownedUnknown"] for q in receipt["queues"]},
                         {name: [job] for name, job in pending.items()})
        self.assertEqual(self.queue_bytes(), before)
        self.assertEqual(self.execute("stop")[1], 0)

    def test_changed_pid_record_preserves_confirmed_stop_in_operator_receipt(self):
        configs, _ = normalized(self.raw, self.checkout)
        _, state, role, spec, _, _ = op.role_plan(configs)[0]
        state.mkdir()
        path = state / (role + ".pid")
        record = {"pid": 12345, "marker": spec["marker"], "command": spec["command"],
                  "binding": spec["binding"], "operator": {"schema": ow.SCHEMA,
                  "created": 123, "jobHandle": 456, "revision": self.head}}
        path.write_text(json.dumps(record), encoding="utf-8")
        other = {**record, "pid": 99999}
        self.backend = ow.Windows.__new__(ow.Windows)
        original_verified = self.backend.verified

        @contextmanager
        def verified(state_dir, role_name, actual_spec):
            if (state_dir, role_name) == (state, role):
                self.assertEqual(actual_spec, spec)
                yield "running", record["pid"], 99, record
            else:
                with original_verified(state_dir, role_name, actual_spec) as observation:
                    yield observation

        def terminate(job):
            self.assertEqual(job, 99)
            self.assertTrue((state / ".launch.lock").is_dir())
            path.write_text(json.dumps(other), encoding="utf-8")
            return True

        job_id = self.make_claim("primary")
        before = self.queue_bytes()
        with patch.object(self.backend, "verified", side_effect=verified), \
                patch.object(self.backend, "members", side_effect=[{12345, 12346}, set()]), \
                patch.object(ow.job_tree, "terminate_job", side_effect=terminate) as kill:
            receipt, code = self.execute("stop")
        self.assertEqual((receipt["outcome"], code), ("partial", 2))
        self.assertEqual(receipt["roles"][0], {"queue": "primary", "role": role,
            "state": "partial", "pid": 12345, "killedPids": [12345, 12346],
            "reason": "role-record-changed", "terminationConfirmed": True})
        self.assertEqual(len(receipt["roles"]), 4)
        self.assertTrue(all(r["state"] == "not-recorded" for r in receipt["roles"][1:]))
        kill.assert_called_once_with(99)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), other)
        self.assertFalse((state / ".launch.lock").exists())
        self.assertEqual(receipt["queues"][0]["ownedUnknown"], [job_id])
        self.assertEqual(self.queue_bytes(), before)

    def test_foreign_role_refused_other_roles_stopped(self):
        self.assertEqual(self.execute()[1], 0)
        foreign = (Path(self.raw["queues"]["primary"]["stateDir"]), "worker")
        self.backend.foreign.add(foreign)
        receipt, code = self.execute("stop")
        self.assertEqual((receipt["outcome"], code), ("partial", 2))
        self.assertEqual(set(self.backend.live), {foreign})
        self.assertEqual(len(self.backend.stopped), 2)
        self.assertIn("foreign-command", [r.get("reason") for r in receipt["roles"]])

    def test_busy_state_refuses_only_its_roles_on_stop(self):
        self.assertEqual(self.execute()[1], 0)
        state = Path(self.raw["queues"]["primary"]["stateDir"])
        lock = op.launch._acquire_launch_lock(state, immediate=True)
        try:
            receipt, code = self.execute("stop")
            self.assertEqual((receipt["outcome"], code), ("partial", 2))
            self.assertEqual(set(self.backend.live), {(state, "worker"), (state, "cleaner")})
            self.assertEqual(len(self.backend.stopped), 1)
            self.assertTrue(all(r["state"] == "refused" for r in receipt["roles"]
                                if r["queue"] == "primary"))
        finally:
            op.launch._release_launch_lock(lock)

    def crash_launcher(self, state):
        # Actual subprocess acquires the common lock and exits without release.
        code = ("import os,sys; sys.path.insert(0,sys.argv[1]); "
                "from pathlib import Path; import launch; "
                "lease=launch._acquire_launch_lock(Path(sys.argv[2]), immediate=True); os._exit(0)")
        subprocess.run([sys.executable, "-c", code, str(ROOT / "scripts" / "lenovo_worker"),
                        str(state)], check=True, timeout=30)
        self.assertTrue((state / ".launch.lock" / "owner.json").is_file())

    def test_start_recovers_crashed_launcher_lock(self):
        state = Path(self.raw["queues"]["secondary"]["stateDir"])
        self.crash_launcher(state)
        receipt, code = self.execute()
        self.assertEqual((receipt["outcome"], code), ("ready", 0), receipt)
        self.assertEqual(len(self.backend.spawned), 3)
        self.assertFalse((state / ".launch.lock").exists())

    def test_stop_recovers_crashed_launcher_lock(self):
        self.assertEqual(self.execute()[1], 0)
        state = Path(self.raw["queues"]["primary"]["stateDir"])
        self.crash_launcher(state)
        receipt, code = self.execute("stop")
        self.assertEqual((receipt["outcome"], code), ("stopped", 0), receipt)
        self.assertEqual(self.backend.live, {})
        self.assertFalse((state / ".launch.lock").exists())

    def test_live_or_unknown_legacy_lock_refuses_both_intents(self):
        state = Path(self.raw["queues"]["primary"]["stateDir"])
        lock = state / ".launch.lock"
        lock.mkdir(parents=True)
        owner = lock / "owner.json"
        for raw in (json.dumps({"pid": os.getpid(), "started": "fixture"}), "not-json", None):
            with self.subTest(owner=raw):
                if raw is None:
                    owner.unlink()
                else:
                    owner.write_text(raw, encoding="utf-8")
                os.utime(lock, (1, 1))  # age is not absence evidence
                receipt, code = self.execute()
                self.assertEqual((receipt["reason"], code), ("launch-busy", 2))
                self.assertEqual(self.backend.spawned, [])
                receipt, code = self.execute("stop")
                self.assertEqual((receipt["outcome"], code), ("partial", 2))
                self.assertTrue(all(r["state"] == "refused" and r["reason"] == "launch-busy"
                                    for r in receipt["roles"] if r["queue"] == "primary"))
                self.assertTrue(lock.is_dir())
                self.assertEqual(owner.read_text(encoding="utf-8") if owner.exists() else None, raw)

    def test_lost_worker_or_cleaner_prevents_final_ready(self):
        primary = Path(self.raw["queues"]["primary"]["stateDir"])
        secondary = Path(self.raw["queues"]["secondary"]["stateDir"])
        for lost_role in ("worker", "cleaner"):
            with self.subTest(lost_role=lost_role):
                self.backend = ProcessBoundary()
                start = self.backend.start
                def start_and_lose(state, role, spec, cwd, revision):
                    result = start(state, role, spec, cwd, revision)
                    if (state, role) == (secondary, "worker"):
                        del self.backend.live[(primary, lost_role)]
                    return result
                with patch.object(self.backend, "start", side_effect=start_and_lose):
                    receipt, code = self.execute()
                self.assertEqual((receipt["outcome"], code), ("partial", 2), receipt)
                self.assertEqual(receipt["reason"], "role-readiness-unconfirmed")
                rows = {(r["queue"], r["role"]): r for r in receipt["roles"]}
                self.assertEqual(rows["primary", lost_role]["state"], "refused")
                self.assertEqual(rows["primary", lost_role]["reason"], "role-readiness-unconfirmed")
                self.assertEqual(rows["secondary", "worker"]["state"], "started")
                if lost_role == "cleaner":
                    self.assertEqual(rows["secondary", "cleaner"]["reason"], "shared-cleaner-unconfirmed")

    def test_stop_with_unavailable_queue_still_stops_roles(self):
        self.assertEqual(self.execute()[1], 0)
        Path(self.raw["queues"]["secondary"]["queueDir"]).rename(self.share / "offline")
        receipt, code = self.execute("stop")
        self.assertEqual((receipt["outcome"], code), ("partial", 2))
        self.assertEqual(self.backend.live, {})
        self.assertIsNone(receipt["queues"][1]["ownedUnknown"])


if __name__ == "__main__":
    unittest.main()
