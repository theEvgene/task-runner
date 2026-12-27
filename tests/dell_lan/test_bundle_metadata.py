"""Bundle metadata must describe exactly the bytes hashed in one pass."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS / "dell_lan"))
from dell_lan_common import manifest_digest, sha256_file_and_size


class BundleMetadataTests(unittest.TestCase):
    def test_manifest_parity(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "export.bundle"
            for data in (b"", b"short", bytes(range(256)) * 8192 + b"tail"):
                with self.subTest(length=len(data)):
                    path.write_bytes(data)
                    with patch.object(Path, "read_bytes", side_effect=AssertionError):
                        digest, size = sha256_file_and_size(path)
                    expected = [{"path": path.name, "sha256": hashlib.sha256(data).hexdigest(),
                                 "bytes": len(data)}]
                    actual = [{"path": path.name, "sha256": digest, "bytes": size}]
                    self.assertEqual(expected, actual)
                    self.assertEqual(manifest_digest(expected), manifest_digest(actual))

    def test_partial_read_failure_propagates(self):
        with patch.object(Path, "open") as opened:
            stream = opened.return_value.__enter__.return_value
            stream.readinto.side_effect = [3, OSError("read failed")]
            with self.assertRaisesRegex(OSError, "read failed"):
                sha256_file_and_size(Path("export.bundle"))

    def test_exporters_do_not_load_whole_bundles(self):
        for module in ("dell_lan/lenovo_first_export", "dell_lan/lenovo_base_export",
                       "dell_lan/stage_bundle", "mirror_mr/lenovo_mr_export",
                       "mirror_mr/lenovo_mr_history_export"):
            with self.subTest(module=module):
                source = (SCRIPTS / (module + ".py")).read_text(encoding="utf-8")
                self.assertNotIn("bundle.read_bytes(", source)
