"""Offline staging path regression for Python 3.11-compatible bridge code."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_gitlab.bridge_stage import _stage_text_file, stage_binary_file
from t_gitlab.spec import get_command_spec, render_json_help


class BridgeStagingTests(unittest.TestCase):
    ROOTS = (
        ("/shared/lenovo///", "/shared/lenovo/t-gitlab-staging/"),
        ("C:\\share\\", "C:\\share\\t-gitlab-staging\\"),
        ("\\\\server\\share\\", "\\\\server\\share\\t-gitlab-staging\\"),
    )

    def test_text_staging_preserves_remote_separator_and_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for remote, prefix in self.ROOTS:
                with self.subTest(remote=remote):
                    cfg = {"shared_dell_dir": str(root), "shared_lenovo_dir": remote}
                    local, path = _stage_text_file(
                        content="line 1\nстрока 2", prefix="body", cfg=cfg, op_id="fixture",
                    )
                    self.assertEqual(local.parent, root / "t-gitlab-staging")
                    self.assertEqual(path, prefix + local.name)
                    self.assertEqual(local.read_bytes(), "line 1\nстрока 2".encode("utf-8"))

    def test_binary_staging_preserves_remote_separator_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fixture.png"
            raw = b"\x89PNG\r\n\x1a\n\x00\xff"
            source.write_bytes(raw)
            for remote, prefix in self.ROOTS:
                with self.subTest(remote=remote):
                    cfg = {"shared_dell_dir": str(root), "shared_lenovo_dir": remote}
                    local, path = stage_binary_file(local_file=source, cfg=cfg, op_id="fixture")
                    self.assertEqual(local.parent, root / "t-gitlab-staging")
                    self.assertEqual(path, prefix + local.name)
                    self.assertEqual(local.read_bytes(), raw)
            self.assertEqual(source.read_bytes(), raw)

    def test_common_and_pair_state_discovery_contract(self):
        help_json = render_json_help("source-identity")
        self.assertTrue(help_json["ok"])
        self.assertEqual(help_json["command"], get_command_spec("source-identity"))
        options = {o["name"]: o for o in help_json["command"]["options"]}
        self.assertEqual(options["--pair-state"]["type"], "boolean")
        self.assertTrue(options["--url"]["required"])
        common = {o["name"]: o for o in help_json["common_options"]}
        self.assertEqual(common["--mode"]["default"], "auto")
        self.assertIn("--target", common)
        self.assertIn("--op-id", common)
        self.assertIn("recovery", help_json["bridge_targets"])


if __name__ == "__main__":
    unittest.main()
