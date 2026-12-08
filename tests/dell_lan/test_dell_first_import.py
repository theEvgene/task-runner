"""First verified import: one sealed job becomes one checked Dell copy.

Every case runs the real request writer, the real signed queue, the real
Lenovo first-export driver, and the real Dell importer against a disposable
fixture. The remote is a local bare repository and is never contacted over
the network.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import unittest
from pathlib import Path, PureWindowsPath

from first_fixture import FirstWorkspace, bridge_digest, common_digest, dell_digest, git, lenovo_digest, run

FIRST_IMPORT = Path(__file__).resolve().parents[2] / "scripts" / "dell_lan" / "dell_first_import.py"

from first_fixture import lan_bridge, now_iso

sys.path.insert(0, str(FIRST_IMPORT.parent))
from shell_command import build_for_transport  # noqa: E402


class FirstImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ws = FirstWorkspace().build()
        cls.job = cls.ws.request_first("00000000000000aa")
        cls.ws.run_job(cls.job)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.ws.cleanup()

    def test_import_binds_source_branch_revision_and_bundle(self):
        proc, data = self.ws.import_to(self.ws.root / "copy-one", self.job)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["schema"], "dell-first-import/1")
        self.assertEqual(data["verdict"], "imported")
        self.assertEqual(data["provenance"], "fixture")
        self.assertEqual(data["baseSha"], self.ws.base)
        self.assertEqual(data["refFull"], "refs/heads/main")
        self.assertEqual(data["remoteUrl"], self.ws.remote_url)
        self.assertEqual(data["repo"]["head"], self.ws.base)
        self.assertTrue(data["bundle"]["verified"])
        self.assertTrue(data["manifest"]["match"])
        self.assertTrue(data["manifest"]["returnFileObserved"])
        self.assertEqual(data["driver"]["freshness"], "verified-pinned")
        self.assertEqual(data["dellDriver"]["freshness"], "verified-pinned")
        self.assertEqual(len(data["manifest"]["digest"]), 64)
        self.assertEqual((self.ws.root / "copy-one" / "work.txt").read_text(encoding="utf-8"),
                         "first base\n")

    def test_sealed_result_head_matches_the_imported_copy(self):
        proc, data = self.ws.import_to(self.ws.root / "copy-head", self.job)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        head = git("rev-parse", "--verify", "HEAD", cwd=self.ws.root / "copy-head")
        self.assertEqual(head, data["baseSha"])

    def test_receipt_carries_no_secrets(self):
        _, data = self.ws.import_to(self.ws.root / "copy-clean", self.job)
        text = json.dumps(data)
        self.assertNotIn(self.ws.key_bytes.hex(), text)
        self.assertNotIn("credential", text.lower())
        self.assertNotIn("BEGIN", text)

    def test_one_first_copy_is_never_replaced(self):
        target = self.ws.root / "copy-once"
        proc, data = self.ws.import_to(target, self.job)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc, data = self.ws.import_to(target, self.job)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["reason"], "repo-exists")
        self.assertEqual(data["verdict"], "mismatch")
        head = git("rev-parse", "--verify", "HEAD", cwd=target)
        self.assertEqual(head, self.ws.base)

    def test_a_pre_existing_directory_is_refused(self):
        target = self.ws.root / "copy-busy"
        target.mkdir()
        (target / "other.txt").write_text("чужое\n", encoding="utf-8")
        proc, data = self.ws.import_to(target, self.job)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["reason"], "repo-exists")
        self.assertEqual((target / "other.txt").read_text(encoding="utf-8"), "чужое\n")

    def test_unknown_slot_is_reconciled_with_the_same_id(self):
        job_id = self.ws.request_first("00000000000000bb")
        before = sorted((self.ws.queue / "jobs").glob("*.json"))
        proc, data = self.ws.import_to(
            self.ws.root / "copy-late", job_id, "--fetch-timeout", "0.2", "--poll", "0.05")
        self.assertEqual(proc.returncode, 3)
        self.assertEqual(data["verdict"], "unknown")
        self.assertIn("same job id", data["nextAction"])

        self.ws.run_job(job_id)
        after = sorted((self.ws.queue / "jobs").glob("*.json"))
        self.assertEqual([path.name for path in after], [path.name for path in before],
                         "recovery must not submit a second job")

        proc, data = self.ws.import_to(self.ws.root / "copy-late", job_id)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(data["verdict"], "imported")
        self.assertEqual(data["baseSha"], self.ws.base)

    def test_key_inside_the_shared_folder_is_refused(self):
        shared_key = self.ws.shared / "key-inside.bin"
        shared_key.write_bytes(self.ws.key_bytes)
        try:
            proc, data = self.ws.import_to(
                self.ws.root / "copy-key-inside", self.job,
                "--key-file", str(shared_key))
        finally:
            shared_key.unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["reason"], "key-refused")
        self.assertIn("shared", data["detail"])
        self.assertFalse((self.ws.root / "copy-key-inside").exists())

    def test_key_inside_the_anchor_checkout_is_refused(self):
        key = self.ws.anchor / "key.bin"
        key.write_bytes(self.ws.key_bytes)
        try:
            proc, data = self.ws.import_to(
                self.ws.root / "copy-key-anchor", self.job, "--key-file", str(key))
        finally:
            key.unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(data["reason"], "key-refused")
        self.assertIn("checkout", data["detail"])
        self.assertFalse((self.ws.root / "copy-key-anchor").exists())

    def test_usage_guard_writes_no_receipt(self):
        receipt = self.ws.root / "usage-first.json"
        proc = run([sys.executable, str(FIRST_IMPORT), "--queue", str(self.ws.queue),
                    "--key-file", str(self.ws.key), "--job-id", "not-a-job",
                    "--shared", str(self.ws.shared), "--repo", str(self.ws.anchor),
                    "--repo-out", str(self.ws.root / "copy-usage"),
                    "--remote-url", self.ws.remote_url,
                    "--expected-lenovo-driver-sha256", lenovo_digest(),
                    "--expected-dell-driver-sha256", dell_digest(),
                    "--receipt", str(receipt)])
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(receipt.exists())

    def test_a_relative_anchor_root_is_refused_at_usage(self):
        receipt = self.ws.root / "relative-anchor.json"
        proc = run([sys.executable, str(FIRST_IMPORT), "--queue", str(self.ws.queue),
                    "--key-file", str(self.ws.key), "--job-id", self.job,
                    "--shared", str(self.ws.shared), "--repo", "dell-anchor",
                    "--repo-out", str(self.ws.root / "copy-relative"),
                    "--remote-url", self.ws.remote_url,
                    "--expected-lenovo-driver-sha256", lenovo_digest(),
                    "--expected-dell-driver-sha256", dell_digest(),
                    "--expected-lenovo-common-sha256", common_digest(),
                    "--expected-dell-common-sha256", common_digest(),
                    "--expected-bridge-sha256", bridge_digest(),
                    "--receipt", str(receipt)])
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("absolute", proc.stderr)
        self.assertFalse(receipt.exists())


class WindowsFirstImportTests(unittest.TestCase):
    """Portable Windows argv fixture; no Windows shell or SMB is simulated as native.

    The real first writer generates the request bytes/digest and uses the same
    renderer below. Map only the three known Windows paths to disposable local
    equivalents when invoking the real export driver. The signed job keeps
    the original Windows command; Dell verifies that job, result and bundle.
    """

    TOKEN = "0123456789abcdef"

    def setUp(self):
        self.ws = FirstWorkspace()
        self.addCleanup(self.ws.cleanup)
        self.ws.build()
        self.request = self.ws.first_request(self.TOKEN)
        self.local_parts = [
            sys.executable, str(FIRST_IMPORT.parent / "lenovo_first_export.py"),
            "--request", self.request["requestPath"],
            "--request-sha256", self.request["requestSha256"],
        ]
        self.assertEqual(self.request["dialect"], "cmd")
        self.assertEqual(self.request["command"],
                         build_for_transport(self.local_parts, "cmd"))
        self.parts = [
            r"C:\Program Files\Python\python.exe",
            r"C:\Agent Tools\scripts\dell_lan\lenovo_first_export.py",
            "--request",
            str(PureWindowsPath(r"\\fixture-server\LAN share")
                / ("first-request-" + self.TOKEN + ".json")),
            "--request-sha256", self.request["requestSha256"],
        ]
        self.command = build_for_transport(self.parts, "cmd")

    def signed_job(self, command, *, dialect=None, declared=None, bad_mac=False):
        # Seal even deliberately invalid command shapes to exercise the
        # consumer rather than an optional pre-submit syntax gate.
        job_id = lan_bridge.generate_job_id()
        payload = lan_bridge.build_job_payload(
            job_id=job_id, command=command, working_directory=str(self.ws.root),
            return_files=[self.request["returnFile"]], dialect=dialect,
            receipt_script_path=declared,
        )
        self.publish("jobs", job_id, payload, bad_mac=bad_mac)
        return job_id

    def publish(self, area, job_id, payload, *, bad_mac=False):
        sealed = lan_bridge.seal(payload, self.ws.key_bytes)
        if bad_mac:
            envelope = json.loads(sealed)
            mac = envelope["mac"]
            envelope["mac"] = ("0" if mac[0] != "0" else "1") + mac[1:]
            sealed = json.dumps(envelope).encode("utf-8")
        lan_bridge.publish(str(self.ws.queue / area), job_id, sealed)

    def export(self, digest=None):
        # Explicit local mapping, independent of the verifier/parser under test.
        args = self.local_parts.copy()
        if digest is not None:
            args[-1] = digest
        return run(args, cwd=self.ws.root)

    def seal_worker(self, job_id, proc, *, bad_mac=False):
        manifest = Path(self.request["returnFile"])
        files = ({str(manifest): base64.b64encode(manifest.read_bytes()).decode("ascii")}
                 if manifest.is_file() else {})
        payload = lan_bridge.build_result_payload(
            job_id, "ok" if proc.returncode == 0 else "error", proc.returncode,
            stdout=proc.stdout, stderr=proc.stderr, files=files,
            started_at=now_iso(), finished_at=now_iso(),
        )
        self.publish("results", job_id, payload, bad_mac=bad_mac)

    def assert_refused(self, job_id, name, reason):
        target = self.ws.root / name
        proc, receipt = self.ws.import_to(target, job_id)
        self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
        self.assertEqual(receipt["reason"], reason, receipt)
        self.assertFalse(target.exists(), receipt)

    def test_unc_writer_shape_signed_export_and_import(self):
        job_id = lan_bridge.submit_job(
            str(self.ws.queue), self.ws.key_bytes, self.command, str(self.ws.root),
            return_files=[self.request["returnFile"]], dialect="cmd",
            receipt_script_path=self.parts[1],
        )
        job = lan_bridge.open_envelope(
            lan_bridge.read(str(self.ws.queue / "jobs"), job_id),
            self.ws.key_bytes, "job", job_id)
        self.assertEqual(job["command"], self.command)
        self.assertIn(r"\\fixture-server\LAN share", job["command"])
        proc = self.export()
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.seal_worker(job_id, proc)
        target = self.ws.root / "copy-unc"
        result, receipt = self.ws.import_to(target, job_id)
        self.assertEqual(result.returncode, 0, receipt)
        self.assertEqual(receipt["schema"], "dell-first-import/1")
        self.assertEqual(receipt["verdict"], "imported")
        self.assertEqual(receipt["repo"]["head"], self.ws.base)
        self.assertTrue(receipt["bundle"]["verified"])
        self.assertTrue(receipt["manifest"]["match"])
        self.assertTrue(receipt["manifest"]["returnFileObserved"])
        self.assertEqual(git("rev-parse", "HEAD", cwd=target), self.ws.base)

    def test_legacy_cmd_without_dialect_and_with_bare_flags(self):
        command = self.command.replace('"--request"', "--request").replace(
            '"--request-sha256"', "--request-sha256") + "\n"
        job_id = self.signed_job(command)
        proc = self.export()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.seal_worker(job_id, proc)
        result, receipt = self.ws.import_to(self.ws.root / "copy-legacy", job_id)
        self.assertEqual(result.returncode, 0, receipt)
        self.assertEqual(receipt["repo"]["head"], self.ws.base)

    def test_bad_command_boundaries_refuse_even_with_signed_success(self):
        proc = self.export()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        changes = (
            ("other-driver", 1, r"C:\Agent Tools\wrong.py"),
            ("relative-driver", 1, "lenovo_first_export.py"),
            ("drive-relative", 1, r"C:lenovo_first_export.py"),
            ("rooted-not-absolute", 3, r"\LAN share\first-request-" + self.TOKEN + ".json"),
            ("wrong-request-kind", 3, self.parts[3].replace("first-request-", "base-request-")),
            ("bad-digest", 5, "g" * 64),
        )
        cases = []
        for label, index, value in changes:
            parts = self.parts.copy()
            parts[index] = value
            cases.append((label, build_for_transport(parts, "cmd"), None, None))
        cases.extend((
            ("extra", self.command + " --evil", None, None),
            ("chain", self.command + " & echo success", None, None),
            ("quote-fragments", self.command.replace('"--request"', '"--""request"'), None, None),
            ("expansion", self.command.replace("LAN share", "%TEMP%"), None, None),
            ("wrong-dialect", self.command, "powershell", None),
            ("wrong-script-pin", self.command, None, r"C:\Other\lenovo_first_export.py"),
        ))
        for label, command, dialect, declared in cases:
            with self.subTest(label=label):
                job_id = self.signed_job(command, dialect=dialect, declared=declared)
                self.seal_worker(job_id, proc)
                self.assert_refused(job_id, "copy-" + label, "queue-job-mismatch")

    def test_signed_result_cannot_borrow_a_different_request_token(self):
        parts = self.parts.copy()
        parts[3] = parts[3].replace(self.TOKEN, "fedcba9876543210")
        job_id = self.signed_job(build_for_transport(parts, "cmd"))
        proc = self.export()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.seal_worker(job_id, proc)
        self.assert_refused(job_id, "copy-other-token", "request-malformed")

    def test_wrong_request_digest_is_rejected_by_real_export_driver(self):
        parts = self.parts.copy()
        parts[-1] = "0" * 64 if parts[-1] != "0" * 64 else "1" * 64
        job_id = self.signed_job(build_for_transport(parts, "cmd"))
        proc = self.export(parts[-1])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("request-digest-mismatch", proc.stdout + proc.stderr)
        self.seal_worker(job_id, proc)
        self.assert_refused(job_id, "copy-wrong-digest", "base-job-failed")
        self.assertFalse(Path(self.request["returnFile"]).exists())

    def test_job_and_result_mac_refused_before_import(self):
        proc = self.export()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        job_id = self.signed_job(self.command, bad_mac=True)
        self.seal_worker(job_id, proc)
        self.assert_refused(job_id, "copy-bad-job-mac", "queue-job-unverifiable")
        job_id = self.signed_job(self.command)
        self.seal_worker(job_id, proc, bad_mac=True)
        self.assert_refused(job_id, "copy-bad-result-mac", "queue-result-unverifiable")

    def test_manifest_and_bundle_must_match_signed_result(self):
        job_id = self.signed_job(self.command)
        proc = self.export()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.seal_worker(job_id, proc)
        manifest = Path(self.request["returnFile"])
        original = manifest.read_bytes()
        changed = json.loads(original)
        changed["manifestDigest"] = "0" * 64
        manifest.write_text(json.dumps(changed), encoding="utf-8")
        self.assert_refused(job_id, "copy-bad-manifest", "manifest-mismatch")
        manifest.write_bytes(original)
        bundle = self.ws.shared / ("dell-first-" + self.TOKEN + ".bundle")
        bundle.write_bytes(bundle.read_bytes() + b"tampered")
        self.assert_refused(job_id, "copy-bad-bundle", "artifact-mismatch")


if __name__ == "__main__":
    unittest.main()
