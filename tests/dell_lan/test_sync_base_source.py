"""Signed first-import proof for sync-base, including a stale local checkout."""
import subprocess
import sys
import unittest
from pathlib import Path

from first_fixture import (BRANCH, ROOT, FirstWorkspace, bridge_digest, common_digest,
                           dell_digest, git, lan_bridge, lenovo_digest, now_iso)

sys.path.insert(0, str(ROOT / "scripts"))
from t_git.sync_base_source import SyncError, acquire


class SyncSourceTests(unittest.TestCase):
    def setUp(self):
        self.ws = FirstWorkspace()
        self.addCleanup(self.ws.cleanup)
        self.ws.build()

    def export(self, token):
        job_id = self.ws.request_first(token)
        job = lan_bridge.open_envelope(lan_bridge.read(str(self.ws.queue / "jobs"), job_id),
                                       self.ws.key_bytes, "job", job_id)
        started = now_iso()
        proc = subprocess.run(job["command"], shell=True, cwd=self.ws.root,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=job["timeout_seconds"], check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = lan_bridge.build_result_payload(job_id, "ok", proc.returncode,
                                                 stdout=proc.stdout, stderr=proc.stderr,
                                                 started_at=started, finished_at=now_iso())
        lan_bridge.publish(str(self.ws.queue / "results"), job_id,
                           lan_bridge.seal(result, self.ws.key_bytes))
        return job_id

    def config(self):
        return {"gitlab_remote": self.ws.remote_url, "branch": BRANCH,
                "anchor_repo": str(self.ws.anchor), "local_repos": [],
                "first_import": {
                    "queue": str(self.ws.queue), "shared": str(self.ws.shared),
                    "key_file": str(self.ws.key), "provenance": "fixture",
                    "expected_lenovo_driver_sha256": lenovo_digest(),
                    "expected_dell_driver_sha256": dell_digest(),
                    "expected_lenovo_common_sha256": common_digest(),
                    "expected_dell_common_sha256": common_digest(),
                    "expected_bridge_sha256": bridge_digest(),
                }}

    def test_remote_tip_and_signed_artifact_proof(self):
        stale = self.ws.root / "stale-lenovo"
        git("clone", "-q", self.ws.remote_url, str(stale))
        git("commit", "--allow-empty", "-qm", "remote only", cwd=self.ws.seed)
        git("push", "-q", "origin", BRANCH, cwd=self.ws.seed)
        expected = git("rev-parse", "HEAD", cwd=self.ws.seed)
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=stale), expected)
        job_id = self.export("0123456789abcdef")
        scratch = self.ws.root / "scratch"
        scratch.mkdir()
        source = acquire(self.config(), job_id, scratch)
        self.assertEqual(source.tip, expected)
        self.assertEqual(git("rev-parse", "HEAD", cwd=source.repo), expected)
        self.assertEqual(source.evidence["job_id"], job_id)
        self.assertEqual(len(source.evidence["bundle_sha256"]), 64)
        self.assertEqual(len(source.evidence["manifest_sha256"]), 64)
        with self.assertRaisesRegex(SyncError, "post-plan-source-export-required"):
            source.assert_fresh(exclude_job=job_id)

    def test_tampered_bundle_refuses(self):
        token = "fedcba9876543210"
        job_id = self.export(token)
        bundle = self.ws.shared / f"dell-first-{token}.bundle"
        with bundle.open("ab") as out:
            out.write(b"tamper")
        scratch = self.ws.root / "scratch"
        scratch.mkdir()
        with self.assertRaises(SyncError):
            acquire(self.config(), job_id, scratch)
        self.assertFalse((scratch / "source").exists())


if __name__ == "__main__":
    unittest.main()
