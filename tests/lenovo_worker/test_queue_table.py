"""Offline dual-queue, signed release, timestamp and terminal regressions."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))
sys.path.insert(0, str(ROOT / "scripts" / "lenovo_worker"))
import lan_bridge
import queue_status as model
import queue_screen as cli
import queue_table as table

SECRET = "fixture-secret-command-output-221"
CLAIMED = "2026-11-22T03:01:02+03:00"
STARTED = "2026-11-22T02:02:03+02:00"
FINISHED = "2026-11-22T00:03:04Z"
RELEASED = "2026-11-22T00:04:05+00:00"


class QueueTableTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="queue-status-221-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "base")
        self.head = self.git("rev-parse", "HEAD")
        share = self.root / "share"
        share.mkdir()
        self.raw = {"schema": "lenovo-worker-queues/1", "sharedDir": str(share),
                    "trashDir": str(self.root / "trash"),
                    "smb": {"fixtureLocalDir": str(share)}, "queues": {}}
        self.inputs = {}
        for label in ("primary", "secondary"):
            queue = share / label
            for folder in ("jobs", "results", "claims", "starts", "releases"):
                (queue / folder).mkdir(parents=True)
            key = os.urandom(32)
            key_file = self.root / (label + ".key")
            key_file.write_bytes(key)
            state = self.root / (label + "-state")
            state.mkdir()
            self.raw["queues"][label] = {"queueDir": str(queue), "keyFile": str(key_file),
                                         "stateDir": str(state)}
            self.inputs[label] = (queue, key, state)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(self.raw), encoding="utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.checkout), *args],
                                       text=True, stderr=subprocess.PIPE).strip()

    def seal(self, label, folder, payload):
        queue, key, _ = self.inputs[label]
        raw = lan_bridge.seal(payload, key)
        lan_bridge.publish(str(queue / folder), payload["id"], raw)
        return hashlib.sha256(raw).hexdigest()

    def job(self, label, number):
        job_id = f"{number:032x}"
        payload = lan_bridge.build_job_payload(job_id, SECRET, str(self.root / SECRET))
        digest = self.seal(label, "jobs", payload)
        return job_id, digest

    def claim(self, label, job_id, digest, pid=None, **changes):
        claim = {"schema": "lenovo-job-claim/1", "kind": "claim", "id": job_id,
                 "generation": "a" * 32, "owner": {"instance": "b" * 32,
                 "pid": os.getpid() if pid is None else pid},
                 "resources": ["fixture:" + SECRET], "claimed_at": CLAIMED,
                 "state": "owned-unknown-until-signed-result", "job_envelope_sha256": digest}
        claim.update(changes)
        self.seal(label, "claims", claim)
        return claim

    def start(self, label, claim, **changes):
        start = {**claim, "schema": "lenovo-job-start/1", "kind": "start",
                 "child_pid": 12345, "started_at": STARTED, **changes}
        self.seal(label, "starts", start)

    def finish(self, label, job_id, **changes):
        payload = lan_bridge.build_result_payload(job_id, status="completed", exit_code=0,
                      finished_at=FINISHED, stdout=SECRET, stderr=SECRET,
                      files={"private": SECRET})
        payload.update(changes)
        return self.seal(label, "results", payload)

    def release(self, label, claim, result_digest, **changes):
        release = {**claim, "schema": "lenovo-job-release/1", "kind": "release",
                   "result_envelope_sha256": result_digest, "released_at": RELEASED,
                   **changes}
        self.seal(label, "releases", release)

    def snapshot(self, label, recent=10):
        queue, key, state = self.inputs[label]
        return model.build_snapshot(queue, key, state, recent_limit=recent)

    def invoke(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, "ROOT", self.checkout), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli.main(["--config", str(self.config), *flags])
        return code, out.getvalue(), err.getvalue()

    def private(self, *values):
        for value in values:
            self.assertNotIn(SECRET, value)
            for _, key, _ in self.inputs.values():
                self.assertNotIn(key.hex(), value)

    def test_dual_table_release_timestamps_and_privacy(self):
        pending, _ = self.job("primary", 1)
        mtime = 1795392000
        path = self.inputs["primary"][0] / "jobs" / (pending + ".json")
        os.utime(path, (mtime, mtime))
        active, digest = self.job("secondary", 2)
        claim = self.claim("secondary", active, digest)
        self.start("secondary", claim)
        released, digest = self.job("primary", 3)
        claim = self.claim("primary", released, digest)
        self.release("primary", claim, self.finish("primary", released))
        dead, digest = self.job("secondary", 4)
        self.start("secondary", self.claim("secondary", dead, digest, pid=999999999))
        finished, _ = self.job("secondary", 5)
        self.finish("secondary", finished)
        refused, _ = self.job("primary", 6)
        (self.inputs["primary"][0] / "results" / (refused + ".json")).write_bytes(b"bad")
        before = {p: p.read_bytes() for q, _, _ in self.inputs.values()
                  for p in q.rglob("*.json")}
        with patch.object(model._proc, "is_alive", side_effect=lambda pid: pid == os.getpid()):
            code, out, err = self.invoke("--once")
            self.assertEqual(code, 0, err)
            self.assertIn(self.head, out)
            self.assertIn("Queue", out)
            self.assertIn("Task ID", out)
            self.assertIn("Status", out)
            self.assertIn("Timestamp", out)
            self.assertIn("primary: worker stopped | cleaner stopped", out)
            self.assertIn("secondary: worker stopped | cleaner stopped (shared primary)", out)
            lines = {row.split("|")[1].strip(): row for row in out.splitlines()
                     if "|" in row and len(row.split("|")) == 4}
            for job_id, label, state in ((pending, "primary", "Pending / unknown"),
                    (active, "secondary", "Claimed / start confirmed"),
                    (released, "primary", "Released / success"),
                    (dead, "secondary", "Claimed / owner unconfirmed"),
                    (finished, "secondary", "Finished / success"),
                    (refused, "primary", "Refused / unverified")):
                self.assertTrue(lines[job_id].startswith(label), lines[job_id])
                self.assertIn(state, lines[job_id])
            self.assertIn("2026-11-22 00:02:03Z", lines[active])
            self.assertIn("2026-11-22 00:04:05Z", lines[released])
            self.assertIn("2026-11-22 00:03:04Z", lines[finished])
            self.assertIn("(mtime)", lines[pending])
            self.assertNotIn("running", out.lower())
            self.assertNotIn(str(self.root), out)
            code, raw, err = self.invoke("--json")
        self.assertEqual(code, 0, err)
        combined = json.loads(raw)
        self.assertEqual(combined["schema"], table.SCHEMA)
        self.assertEqual(combined["revision"], self.head)
        self.assertEqual(set(combined["queues"]), {"primary", "secondary"})
        primary = combined["queues"]["primary"]
        self.assertEqual(primary["schema"], model.SNAPSHOT_SCHEMA)
        self.assertEqual(primary["counts"]["finished"], 1)
        self.assertEqual(primary["released"][0]["id"], released)
        self.assertEqual(primary["released"][0]["release"]["timestampSource"], "released_at")
        self.assertEqual(primary["pending"][0]["timestampSource"], "mtime")
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(set(before), {p for q, _, _ in self.inputs.values() for p in q.rglob("*.json")})
        self.private(out, raw, err)

    def test_release_requires_all_bindings_and_does_not_replace_result(self):
        for number, overrides in enumerate((
                {"schema": "wrong"}, {"generation": "c" * 32},
                {"owner": {"instance": "different", "pid": 42}},
                {"resources": []}, {"job_envelope_sha256": "0" * 64},
                {"result_envelope_sha256": "0" * 64}), 10):
            job_id, digest = self.job("primary", number)
            claim = self.claim("primary", job_id, digest)
            self.release("primary", claim, self.finish("primary", job_id), **overrides)
        orphan, digest = self.job("primary", 20)
        self.release("primary", self.claim("primary", orphan, digest), "0" * 64)
        corrupt, _ = self.job("primary", 21)
        self.finish("primary", corrupt)
        (self.inputs["primary"][0] / "releases" / (corrupt + ".json")).write_bytes(b"invalid")
        snap = self.snapshot("primary", recent=0)
        self.assertEqual(snap["released"], [])
        self.assertEqual(len(snap["releaseIssues"]), 7)
        self.assertTrue(all(e["confirmed"] and e["release"]["state"] == "unverified"
                            for e in snap["releaseIssues"]))
        self.assertEqual(snap["counts"]["finished"], 7)
        self.assertEqual([e["id"] for e in snap["refused"]], [orphan])
        text = table.render_table({"primary": snap}, self.head, recent=0)
        self.assertEqual(text.count("release unverified"), 7)
        self.assertIn("Refused / unverified", text)
        self.private(text, json.dumps(snap))

    def test_timestamps_are_normalized_and_untrusted_fields_never_printed(self):
        active, digest = self.job("primary", 30)
        self.claim("primary", active, digest, claimed_at=SECRET,
                   owner={"instance": SECRET, "pid": os.getpid()})
        finished, _ = self.job("primary", 31)
        self.finish("primary", finished, finished_at=SECRET, status=SECRET, exit_code=SECRET)
        claimed, digest = self.job("primary", 32)
        self.claim("primary", claimed, digest)
        with patch.object(model._proc, "is_alive", return_value=True):
            snap = self.snapshot("primary")
        by_id = {row["id"]: row for row in snap["active"]}
        self.assertEqual(by_id[active]["timestampSource"], "mtime")
        self.assertIsNone(by_id[active]["claimedAt"])
        self.assertEqual(by_id[claimed]["timestampSource"], "claimed_at")
        self.assertTrue(by_id[claimed]["timestamp"].startswith("2026-11-22T00:01:02"))
        self.assertEqual(snap["recent"][0]["timestampSource"], "mtime")
        self.assertEqual(snap["recent"][0]["outcome"], "unknown_status")
        self.private(json.dumps(snap), table.render_table({"primary": snap}, self.head))

    def test_recent_cli_retains_releases_at_one_and_zero(self):
        finished_id, _ = self.job("primary", 1)
        self.finish("primary", finished_id)
        released_ids = []
        for n, label in enumerate(self.inputs, start=2):
            job_id, digest = self.job(label, n)
            claim = self.claim(label, job_id, digest)
            self.release(label, claim, self.finish(label, job_id))
            released_ids.append(job_id)

        for limit in (1, 0):
            with self.subTest(recent=limit):
                code, out, err = self.invoke("--once", "--recent", str(limit))
                self.assertEqual(code, 0, err)
                self.assertEqual(out.count("Finished / success"), limit)
                self.assertEqual(out.count(finished_id), limit)
                self.assertEqual(out.count("Released / success"), 2)
                for job_id in released_ids:
                    self.assertIn(job_id, out)

    def test_lost_secondary_and_single_json_compatibility(self):
        queue, _, state = self.inputs["secondary"]
        (queue / "results").rename(queue / "offline")
        code, raw, err = self.invoke("--json")
        self.assertEqual(code, 0, err)
        queues = json.loads(raw)["queues"]
        self.assertEqual(queues["primary"]["connection"]["state"], "ok")
        self.assertEqual(queues["secondary"]["connection"]["state"], "lost")
        primary = self.raw["queues"]["primary"]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--queue", primary["queueDir"], "--key-file",
                             primary["keyFile"], "--state-dir", primary["stateDir"], "--json"])
        self.assertEqual(code, 0)
        legacy = json.loads(out.getvalue())
        self.assertEqual(legacy["schema"], model.SNAPSHOT_SCHEMA)
        self.assertEqual(legacy["queue"], primary["queueDir"])
        self.assertIn("recent", legacy)
        self.assertIn("counts", legacy)

    def test_shared_cleaner_conflict_does_not_claim_health(self):
        primary = self.snapshot("primary")
        secondary = self.snapshot("secondary")
        primary["cleaner"]["state"] = "up"
        secondary["cleaner"]["state"] = "unknown"
        combined = table.combined({"primary": primary, "secondary": secondary},
                    {"primary": {"sharedDir": "same"}, "secondary": {"sharedDir": "same"}},
                    self.head)
        self.assertEqual(combined["queues"]["secondary"]["cleaner"]["state"], "unknown")
        self.assertNotIn("sharedFrom", combined["queues"]["secondary"]["cleaner"])

    def test_revision_unknown_for_non_checkout(self):
        self.assertEqual(table.checkout_revision(self.checkout), self.head)
        self.assertIsNone(table.checkout_revision(self.root))
        self.assertIn("Checkout HEAD: unknown",
                      table.render_table({}, None))


class TableLimitTests(unittest.TestCase):
    def test_recent_finished_limit_is_global_and_never_hides_releases(self):
        queues = {}
        for offset, label in enumerate(("primary", "secondary")):
            # Interleaved times distinguish global ordering from queue concatenation.
            queues[label] = {
                "worker": {}, "cleaner": {}, "connection": {"state": "ok"},
                "recentUnreleased": [
                    {"id": f"{n:032x}", "outcome": "success",
                     "timestamp": f"2026-11-22T00:{n:02d}:00Z"}
                    for n in range(1 + offset, 25, 2)
                ],
                "released": [
                    {"id": f"{n:032x}", "outcome": "success",
                     "release": {"timestamp": RELEASED}}
                    for n in range(30, 43)
                ],
            }

        out = table.render_table(queues, revision=None)
        finished = [line for line in out.splitlines() if "Finished / success" in line]
        self.assertEqual(len(finished), 10)
        for n, line in zip(range(24, 14, -1), finished):
            self.assertIn(f"{n:032x}", line)
        self.assertEqual(out.count("Released / success"), 26)

        out = table.render_table(queues, revision=None, recent=0)
        self.assertNotIn("Finished / success", out)
        self.assertEqual(out.count("Released / success"), 26)


class RefreshTests(unittest.TestCase):
    def test_refresh_reuses_alternate_screen_and_restores_on_interrupt(self):
        output = io.StringIO()
        calls = iter(("frame one\n", "frame two\n"))
        waits = []
        def sleep(interval):
            waits.append(interval)
            if len(waits) == 2:
                raise KeyboardInterrupt
        with patch.object(table, "terminal_mode", side_effect=lambda stream: contextlib.nullcontext(True)):
            with self.assertRaises(KeyboardInterrupt):
                table.watch(lambda: next(calls), 5, output, sleep)
        result = output.getvalue()
        self.assertEqual(result.count("\x1b[?1049h"), 1)
        self.assertEqual(result.count("\x1b[H\x1b[2J"), 2)
        self.assertTrue(result.endswith("\x1b[?25h\x1b[?1049l"))
        self.assertEqual(waits, [5, 5])

    def test_redirected_watch_shows_one_plain_snapshot(self):
        output = io.StringIO()
        self.assertFalse(table.watch(lambda: "one\n", 5, output,
                    lambda _: self.fail("redirected output must not sleep")))
        self.assertEqual(output.getvalue(), "one\n")


if __name__ == "__main__":
    unittest.main()
