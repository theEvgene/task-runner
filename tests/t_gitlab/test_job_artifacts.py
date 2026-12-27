"""Synthetic binary and signed-queue tests: no network or native worker."""
import hashlib
import io
import json
import struct
import tempfile
import unittest
import warnings
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from bridge_target_fixtures import TargetFixture, parser_double, bridge
from gitlab_fakes import FakeGitLab, COMPLETE, KEY1, SHA1, SHA2, URL1
from t_gitlab.artifact_archive import checked_zip
from t_gitlab.job_artifacts import baseline_path, export_job_artifacts, verify_shared_manifest
from t_gitlab.models import TGitlabError, EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN

BASELINE = "tests/example.spec.ts-snapshots/shot.png"
PARAMS = {"url": URL1, "expected_sha": SHA1, "job_id": 24}


def png(rgb):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(rgb))) + chunk(b"IEND", b""))


EXPECTED = png((0, 0, 0))
DIFF = png((255, 0, 0))
ACTUAL = png((0, 255, 0))
OTHER = png((0, 0, 255))


def zip_bytes(entries):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return data.getvalue()


def fixture_zip(stable_count=2):
    entries, specs = [], []
    for test_id, actuals, message, baseline in [
        ("stable", [ACTUAL] * stable_count, "Error: expect(page).toHaveScreenshot()\n1 pixels (ratio 1) are different.", BASELINE),
        ("unstable", [ACTUAL, OTHER], "Error: expect(page).toHaveScreenshot()\n1 pixels are different.", None),
        ("timeout", [ACTUAL], "TimeoutError: toHaveScreenshot timed out", BASELINE),
        ("functional", [ACTUAL], "Error: expect(value).toBe(42)", BASELINE),
    ]:
        results = []
        for attempt, actual in enumerate(actuals):
            attachments = []
            for role, body in [("actual", actual), ("expected", EXPECTED), ("diff", DIFF)]:
                name = f"test-results/{test_id}-{attempt}/shot-{role}.png"
                entries.append((name, body))
                attachments.append({"name": f"shot-{role}.png", "path": name, "contentType": "image/png"})
            error = message + ("\nSnapshot: " + baseline if baseline else "")
            results.append({"retry": attempt, "status": "failed", "attachments": attachments,
                            "errors": [{"message": error}]})
        specs.append({"id": test_id, "file": "tests/example.spec.ts",
                      "tests": [{"projectId": "chromium", "results": results}]})
    entries.append(("report.json", json.dumps({"stats": {}, "suites": [{"specs": specs}]})))
    entries.append(("unrelated.txt", b"ignored artifact"))
    return zip_bytes(entries)


class ArtifactFake(FakeGitLab):
    def __init__(self):
        super().__init__()
        self.add_mr(KEY1, SHA1)
        self.pipelines[KEY1] = [{"id": 12, "sha": SHA1, "status": "failed"}]
        self.details[12] = {"id": 12, "sha": SHA1, "status": "failed", "project_id": 1}
        self.details[13] = {"id": 13, "sha": SHA1, "status": "failed", "project_id": 1}
        self.job = {"id": 24, "name": "playwright", "status": "failed",
                    "commit": {"id": SHA1}, "pipeline": {"id": 13}}
        self.jobs[13] = [self.job]
        self.raw = fixture_zip()
        self.downloads = 0

    def paginate(self, host, path):
        if path.split("?")[0].endswith("/12/bridges"):
            return {"items": [{"id": 23, "name": "child", "downstream_pipeline":
                               {"id": 13, "sha": SHA1, "project_id": 1}}],
                    "completeness": dict(COMPLETE)}
        return super().paginate(host, path)

    def get(self, host, path):
        if path.endswith("/jobs/24"):
            return self.job
        if "/repository/files/" in path:
            return {"file_path": BASELINE, "ref": SHA1, "content_sha256": hashlib.sha256(EXPECTED).hexdigest()}
        return super().get(host, path)

    def get_binary(self, host, path, *, max_bytes):
        self.downloads += 1
        assert path.endswith("/jobs/24/artifacts")
        assert len(self.raw) <= max_bytes
        return self.raw


class ArtifactTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake = ArtifactFake()

    def export(self, root=None):
        return export_job_artifacts(self.fake, mr_url=URL1, expected_sha=SHA1,
                                    job_id=24, chunk_dir=root or self.root)

    def test_twenty_attempts_share_one_lookup_per_export(self):
        self.fake.raw = fixture_zip(stable_count=20)
        with patch.object(self.fake, "get", wraps=self.fake.get) as get:
            for count in (1, 2):
                receipt, _ = self.export()
                self.assertEqual(receipt["pair_count"], 22)
                self.assertEqual(receipt["unresolved_count"], 2)
                self.assertEqual(sum("/repository/files/" in c.args[1] for c in get.call_args_list), count)

    def test_only_verified_results_are_reused_and_digest_is_checked_each_time(self):
        digest = hashlib.sha256(EXPECTED).hexdigest()
        valid = {"file_path": BASELINE, "ref": SHA1, "content_sha256": digest}
        responses = [TGitlabError("temporary", "retry", exit_code=EXIT_UNKNOWN),
                     dict(valid, ref=SHA2), dict(valid, file_path="wrong.png"),
                     dict(valid, content_sha256="0" * 64), valid, valid]
        verified = {}

        def lookup(hint=BASELINE, expected=digest):
            return baseline_path(self.fake, "host", "project", SHA1, hint, expected, verified=verified)

        with patch.object(self.fake, "get", side_effect=responses) as get:
            for _ in range(4):
                self.assertIsNone(lookup())
            self.assertEqual(lookup(), BASELINE)
            self.assertEqual(lookup("./" + BASELINE.replace("/", "\\")), BASELINE)
            self.assertIsNone(lookup(expected="0" * 64))
            self.assertIsNone(lookup("../" + BASELINE))
            self.assertEqual(get.call_count, 5)
            self.assertIsNone(lookup("other.png"))
            self.assertEqual(get.call_count, 6)

    def test_head_drift_after_snapshot_lookup_discards_export(self):
        with patch("t_gitlab.job_artifacts._read_head", side_effect=[SHA1, SHA1, SHA2]):
            with self.assertRaises(TGitlabError) as err:
                self.export()
        self.assertEqual(err.exception.code, "artifact_head_changed")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_exact_pngs_retry_classification_and_unresolved_baseline(self):
        receipt, code = self.export()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(receipt["pair_count"], 4)
        self.assertEqual(receipt["unresolved_count"], 2)
        manifest_path = Path(receipt["manifest"]["path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["archive"]["sha256"], hashlib.sha256(self.fake.raw).hexdigest())
        self.assertEqual(manifest["archive"]["size_bytes"], len(self.fake.raw))
        self.assertEqual((manifest["parent_pipeline_id"], manifest["child_pipeline_id"]), (12, 13))
        self.assertEqual(manifest["expected_sha"], SHA1)
        for pair in manifest["pairs"]:
            stable = pair["test_id"].startswith("stable:")
            self.assertEqual(pair["retry_actuals"], "identical" if stable else "different")
            self.assertEqual(pair["baseline_path"], BASELINE if stable else None)
            for role, expected in [("actual", OTHER if not stable and pair["attempt"] else ACTUAL),
                                   ("expected", EXPECTED), ("diff", DIFF)]:
                image = pair["images"][role]
                self.assertEqual((manifest_path.parent / image["file"]).read_bytes(), expected)
                self.assertEqual(image["sha256"], hashlib.sha256(expected).hexdigest())
                self.assertEqual(image["size_bytes"], len(expected))
        self.assertEqual(verify_shared_manifest(receipt, PARAMS, self.root)["manifest"]["path"], str(manifest_path))
        self.assertEqual(len(list(manifest_path.parent.glob("*.png"))), 12)

    def test_foreign_job_and_old_head_fail_before_download(self):
        self.fake.job = {**self.fake.job, "pipeline": {"id": 99}}
        with self.assertRaises(TGitlabError) as err:
            self.export()
        self.assertEqual(err.exception.code, "job_provenance_unverified")
        self.fake.mrs[KEY1]["sha"] = SHA2
        with self.assertRaises(TGitlabError) as err:
            self.export()
        self.assertEqual(err.exception.code, "artifact_head_changed")
        self.assertEqual(self.fake.downloads, 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_archive_rejects_traversal_duplicates_crc_and_limits(self):
        bad = [
            zip_bytes([("../escape.png", ACTUAL)]),
            zip_bytes([("A.png", ACTUAL), ("a.png", OTHER)]),
            zip_bytes([("payload.txt", b"unique CRC payload")]).replace(b"unique CRC payload", b"unique CRC payloae", 1),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:20]), self.assertRaises(TGitlabError):
                with checked_zip(raw):
                    pass
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            raw = zip_bytes([("a.png", ACTUAL), ("a.png", OTHER)])
        with self.assertRaises(TGitlabError):
            checked_zip(raw)
        with patch("t_gitlab.artifact_archive.MAX_ARCHIVE", 4), self.assertRaises(TGitlabError):
            checked_zip(self.fake.raw)

    def test_tampered_binary_rejected_even_with_unchanged_manifest(self):
        receipt, _ = self.export()
        path = Path(receipt["manifest"]["path"]).parent / "0001-actual.png"
        path.write_bytes(OTHER)
        with self.assertRaises(TGitlabError) as err:
            verify_shared_manifest(receipt, PARAMS, self.root)
        self.assertEqual(err.exception.code, "artifact_transfer_unverified")

    def test_signed_transport_reads_shared_manifest_and_bytes(self):
        fx = TargetFixture(self.root)
        op = "artifact-transport-fixture"
        with parser_double():
            code, _ = fx.cli("job-artifacts", "--url", URL1, "--expected-sha", SHA1,
                             "--job-id", "24", "--op-id", op, *fx.named_args())
        self.assertEqual(code, EXIT_UNKNOWN)
        job_id = fx.store.get_operation(op)["job_id"]
        share = Path(fx.config["targets"]["secondary"]["shared_dell_dir"]) / "t-gitlab-chunks"
        receipt, _ = self.export(share)
        receipt["op_id"] = op
        result = bridge.build_result_payload(job_id, "completed", exit_code=0, stdout=json.dumps(receipt))
        bridge.publish(str(fx.queues["secondary"] / "results"), job_id,
                       bridge.seal(result, fx.keys["secondary"]))
        code, result = fx.cli("resume", "--op-id", op, *fx.named_args())
        self.assertEqual(code, EXIT_OK)
        manifest_path = Path(result["manifest"]["path"])
        self.assertEqual(manifest_path.parent.parent, share)
        self.assertEqual((manifest_path.parent / "0001-actual.png").read_bytes(), ACTUAL)
        self.assertEqual(len(fx.job_files("secondary")), 1)
        # Replaying a completed operation must not return success for changed bytes.
        (manifest_path.parent / "0001-actual.png").write_bytes(OTHER)
        code, result = fx.cli("resume", "--op-id", op, *fx.named_args())
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertEqual(result["error"]["code"], "artifact_transfer_unverified")
        self.assertEqual(len(fx.job_files("secondary")), 1)

    def test_completed_replay_requires_shared_directory(self):
        fx = TargetFixture(self.root)
        op = "artifact-replay-shared-dir"
        with parser_double():
            code, _ = fx.cli("job-artifacts", "--url", URL1, "--expected-sha", SHA1,
                             "--job-id", "24", "--op-id", op, *fx.named_args())
        self.assertEqual(code, EXIT_UNKNOWN)
        share = Path(fx.config["targets"]["secondary"]["shared_dell_dir"]) / "t-gitlab-chunks"
        receipt, _ = self.export(share)
        receipt["op_id"] = op
        job_id = fx.store.get_operation(op)["job_id"]
        result = bridge.build_result_payload(job_id, "completed", exit_code=0, stdout=json.dumps(receipt))
        bridge.publish(str(fx.queues["secondary"] / "results"), job_id,
                       bridge.seal(result, fx.keys["secondary"]))
        self.assertEqual(fx.cli("resume", "--op-id", op, *fx.named_args())[0], EXIT_OK)
        # A replay that cannot re-verify the manifest fails closed before success,
        # even though the completed receipt is already stored.
        from t_gitlab.bridge_runner import execute_via_bridge
        with self.assertRaises(TGitlabError) as err:
            execute_via_bridge(command="job-artifacts", params=PARAMS, cfg={},
                               store=fx.store, op_id=op)
        self.assertEqual(err.exception.code, "shared_dir_required")
        self.assertEqual((err.exception.exit_code, EXIT_INVALID), (EXIT_INVALID, 2))
        self.assertEqual(len(fx.job_files("secondary")), 1)

    def test_ci_wait_reports_verified_failed_child_job(self):
        from gitlab_fakes import run_cli
        code, result = run_cli(["ci-wait", "--url", URL1, "--expected-sha", SHA1,
                                "--max-polls", "1", "--interval-seconds", "0",
                                "--state-dir", str(self.root / "state"), "--mode", "lenovo-local"], self.fake)
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertEqual(result["job_diagnostics"]["sha_verified_job_ids"], [24])
        self.assertIn("24", json.dumps(result["next_actions"]))


UPSTREAM_BASELINE = "tests/example.spec.ts-snapshots/shot-chromium-linux.png"
UPSTREAM_ROOT = "/builds/group/project"
UPSTREAM_PREFIX = "test-results/example-chromium-0/shot-chromium-linux"


def upstream_zip(root_dir=UPSTREAM_ROOT, expected_path=None):
    expected_path = expected_path or f"{root_dir}/{UPSTREAM_BASELINE}"
    attachments = [
        {"name": "shot-chromium-linux-expected", "path": expected_path, "contentType": "image/png"},
        {"name": "shot-chromium-linux-actual", "path": f"{UPSTREAM_ROOT}/{UPSTREAM_PREFIX}-actual.png"},
        {"name": "shot-chromium-linux-diff", "path": f"{UPSTREAM_ROOT}/{UPSTREAM_PREFIX}-diff.png"},
    ]
    entries = [
        (f"{UPSTREAM_PREFIX}-expected.png", EXPECTED),
        (f"{UPSTREAM_PREFIX}-actual.png", ACTUAL),
        (f"{UPSTREAM_PREFIX}-diff.png", DIFF),
        ("report.json", json.dumps({"config": {"rootDir": root_dir}, "stats": {}, "suites": [{
            "specs": [{"id": "example.spec.ts:7", "file": "tests/example.spec.ts", "tests": [{
                "projectName": "chromium", "results": [{"retry": 0, "status": "failed",
                "errors": [{"message": "Error: expect(page).toHaveScreenshot()\n1 pixels are different."}],
                "attachments": attachments}]}]}]}]})),
    ]
    return zip_bytes(entries)


class UpstreamArtifactFake(ArtifactFake):
    """Reporter shape from upstream Playwright; expected path is the repo file."""

    def get(self, host, path):
        if "/repository/files/" in path:
            from urllib.parse import unquote
            relative = unquote(path.split("/repository/files/", 1)[1].split("?")[0])
            return {"file_path": relative, "ref": SHA1,
                    "content_sha256": hashlib.sha256(EXPECTED).hexdigest()}
        return super().get(host, path)


class UpstreamReporterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake = UpstreamArtifactFake()

    def export(self):
        return export_job_artifacts(self.fake, mr_url=URL1, expected_sha=SHA1,
                                    job_id=24, chunk_dir=self.root)

    def test_expected_attachment_pairs_with_legacy_archive_copy(self):
        self.fake.raw = upstream_zip()
        receipt, code = self.export()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual((receipt["pair_count"], receipt["unresolved_count"]), (1, 0))
        manifest = json.loads(Path(receipt["manifest"]["path"]).read_text(encoding="utf-8"))
        pair = manifest["pairs"][0]
        self.assertEqual(pair["images"]["expected"]["archive_path"], f"{UPSTREAM_PREFIX}-expected.png")
        self.assertEqual(pair["images"]["actual"]["archive_path"], f"{UPSTREAM_PREFIX}-actual.png")
        self.assertEqual(pair["baseline_path"], UPSTREAM_BASELINE)
        self.assertEqual(pair["baseline_mapping"], "verified")
        self.assertEqual(pair["images"]["expected"]["sha256"], hashlib.sha256(EXPECTED).hexdigest())

    def test_absolute_snapshot_outside_root_dir_stays_unresolved(self):
        self.fake.raw = upstream_zip(expected_path="/elsewhere/tests/example.spec.ts-snapshots/shot-chromium-linux.png")
        receipt, code = self.export()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(receipt["pair_count"], 1)
        self.assertEqual(receipt["unresolved_count"], 1)
        manifest = json.loads(Path(receipt["manifest"]["path"]).read_text(encoding="utf-8"))
        self.assertIsNone(manifest["pairs"][0]["baseline_path"])
        self.assertEqual(manifest["pairs"][0]["baseline_mapping"], "unresolved")


if __name__ == "__main__":
    unittest.main()
