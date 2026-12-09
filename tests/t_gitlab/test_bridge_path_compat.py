"""Portable staging contract, including Windows paths on a POSIX Dell fixture."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.bridge_stage import _stage_text_file, stage_binary_file


class StagingPathCompatibilityTests(unittest.TestCase):
    def test_text_and_binary_keep_remote_path_spelling(self):
        for remote, prefix in (
            ("/tmp/lenovo/", "/tmp/lenovo/t-gitlab-staging/"),
            ("C:\\Share\\", "C:\\Share\\t-gitlab-staging\\"),
            ("\\\\SERVER\\share\\", "\\\\SERVER\\share\\t-gitlab-staging\\"),
        ):
            with self.subTest(remote=remote), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = {"shared_dell_dir": str(root), "shared_lenovo_dir": remote}
                source = root / "image.png"
                source.write_bytes(b"fixture")
                text, text_remote = _stage_text_file(
                    content="fixture", prefix="body", cfg=cfg, op_id="compat")
                binary, binary_remote = stage_binary_file(
                    local_file=source, cfg=cfg, op_id="compat")
                self.assertEqual(text.read_text(encoding="utf-8"), "fixture")
                self.assertEqual(binary.read_bytes(), b"fixture")
                self.assertEqual(text_remote, prefix + text.name)
                self.assertEqual(binary_remote, prefix + binary.name)


if __name__ == "__main__":
    unittest.main()
