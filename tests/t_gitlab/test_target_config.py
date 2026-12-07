"""Named bridge routes remain whole, explicit, secret-free, and resumable."""

from __future__ import annotations

import argparse
import base64
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_gitlab.bridge_stage import _load_key_checked, bridge_cfg_from_args, load_bridge_config, resolve_shared_dell_dir
from t_gitlab.bridge_target import check_route, resolve_named_bridge_config, route_snapshot
from t_gitlab.models import TGitlabError
from t_lan.config import resolve_target_config
from t_lan.models import TLanError


class TargetConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "targets.json"
        self.key = b"secondary-key-" + b"X" * 18
        self.assertEqual(len(self.key), 32)
        self.secondary = {
            "queue_dir": str(self.root / "queue-secondary"),
            "key_file": str(self.root / "secondary.key"), "key_format": "base64",
            "lenovo_python": "C:/Python/python.exe", "lenovo_checkout": "D:/work/secondary",
            "shared_dell_dir": str(self.root / "share-secondary"),
            "shared_lenovo_dir": "D:/shared/secondary", "wait_seconds": 40.0,
            "poll_seconds": 0.1, "job_timeout_seconds": 240, "max_output_bytes": 8192,
        }
        self.primary = {**self.secondary, "queue_dir": str(self.root / "queue-primary"),
                        "key_file": str(self.root / "primary.key"), "key_format": "raw",
                        "lenovo_checkout": "D:/work/primary"}
        self.raw = {"schema": "task-runner/lan-targets/1", "default_target": "primary",
                    "targets": {"primary": self.primary, "secondary": self.secondary}}
        self.write_config()
        Path(self.secondary["key_file"]).write_bytes(base64.b64encode(self.key))
        Path(self.primary["key_file"]).write_bytes(b"primary-key-" + b"Y" * 20)

    def write_config(self):
        self.path.write_text(json.dumps(self.raw), encoding="utf-8")

    def args(self, **overrides):
        fields = {name: None for name in (
            "target", "config", "queue", "key_file", "key_format", "lenovo_python",
            "lenovo_checkout", "shared_dell_dir", "shared_lenovo_dir", "job_timeout",
            "max_output", "wait", "poll",
        )}
        fields.update({"target": "secondary", "config": str(self.path), **overrides})
        return argparse.Namespace(**fields)

    def named(self, **overrides):
        return bridge_cfg_from_args(self.args(**overrides))

    def test_selects_entire_secondary_profile_without_reading_key_or_environment_mix(self):
        env = {"T_LAN_CONFIG": str(self.path), "T_GITLAB_QUEUE": str(self.root / "wrong"),
               "T_GITLAB_KEY_FILE": str(self.root / "wrong.key"),
               "T_GITLAB_LENOVO_CHECKOUT": "C:/wrong", "T_GITLAB_LENOVO_PYTHON": "C:/wrong.exe"}
        with mock.patch.dict(os.environ, env), mock.patch("t_lan.config.bridge.load_key") as key_read:
            cfg = self.named(config=None)
        key_read.assert_not_called()
        self.assertEqual(cfg["bridge_target"], "secondary")
        for field in ("queue_dir", "key_file", "key_format", "lenovo_python", "lenovo_checkout",
                      "shared_dell_dir", "shared_lenovo_dir"):
            self.assertEqual(cfg[field], self.secondary[field], field)
        self.assertEqual((cfg["wait"], cfg["poll"], cfg["job_timeout"], cfg["max_output"]), (40.0, 0.1, 240, 8192))
        self.assertEqual(cfg["bridge_route"], route_snapshot(cfg))
        self.assertNotIn(self.key.decode(), json.dumps(cfg))

    def test_unknown_target_refuses_before_key_read_even_with_all_direct_overrides(self):
        with mock.patch("t_lan.config.bridge.load_key") as key_read:
            with self.assertRaises(TGitlabError) as caught:
                self.named(target="missing", queue=self.primary["queue_dir"],
                           key_file=self.primary["key_file"], lenovo_python="C:/Python/python.exe",
                           lenovo_checkout="D:/work/primary")
        self.assertEqual(caught.exception.code, "target_not_found")
        key_read.assert_not_called()

    def test_strict_canonical_resolver_does_not_skip_file_when_direct_settings_are_present(self):
        overrides = {"queue": self.primary["queue_dir"], "key_file": self.primary["key_file"]}
        with mock.patch.dict(os.environ, {"T_LAN_CONFIG": str(self.path)}):
            with self.assertRaises(TLanError) as caught:
                resolve_target_config(target="missing", overrides=overrides, require_declared_target=True)
            legacy = resolve_target_config(target="missing", overrides=overrides)
        self.assertEqual(caught.exception.code, "target_not_found")
        self.assertEqual(legacy["target"], "missing")
        self.assertEqual(legacy["queue_dir"], self.primary["queue_dir"])

    def test_flat_config_cannot_be_renamed_into_an_undeclared_target(self):
        self.raw = {"schema": "task-runner/lan-bridge-config/1", **self.secondary}
        self.write_config()
        with self.assertRaises(TGitlabError) as caught:
            self.named()
        self.assertEqual(caught.exception.code, "target_not_found")
        self.raw["target"] = "secondary"
        self.write_config()
        self.assertEqual(self.named()["bridge_target"], "secondary")
        self.assertEqual(load_bridge_config(config_path=self.path)["queue_dir"], self.secondary["queue_dir"])

    def test_legacy_direct_route_keeps_old_defaults_and_ignores_t_lan_profile(self):
        with mock.patch.dict(os.environ, {"T_LAN_CONFIG": str(self.path)}):
            cfg = bridge_cfg_from_args(self.args(
                target=None, config=None, queue=self.primary["queue_dir"],
                key_file=self.primary["key_file"], lenovo_python="C:/legacy/python.exe",
                lenovo_checkout="D:/legacy/checkout",
            ))
        self.assertNotIn("bridge_route", cfg)
        self.assertNotIn("bridge_target", cfg)
        self.assertEqual(cfg["queue_dir"], self.primary["queue_dir"])
        self.assertEqual(cfg["lenovo_checkout"], "D:/legacy/checkout")
        self.assertEqual((cfg["wait"], cfg["poll"], cfg["job_timeout"], cfg["max_output"], cfg["key_format"]),
                         (600.0, 30.0, 300, 262144, "raw"))

    def test_conflicting_explicit_fields_are_rejected_without_disclosing_values(self):
        conflicts = {
            "queue": str(self.root / "private-other-queue"),
            "key_file": str(self.root / "private-other-key"), "key_format": "raw",
            "lenovo_python": "C:/private-other-python.exe", "lenovo_checkout": "D:/private-other-work",
            "shared_dell_dir": str(self.root / "private-other-share"),
            "shared_lenovo_dir": "D:/private-other-share", "job_timeout": 300, "max_output": 4096,
        }
        for field, value in conflicts.items():
            with self.subTest(field=field), mock.patch("t_lan.config.bridge.load_key") as key_read:
                with self.assertRaises(TGitlabError) as caught:
                    self.named(**{field: value})
                error = caught.exception.to_dict()
                self.assertEqual(error["error"]["code"], "bridge_target_conflict")
                self.assertNotIn(str(value), json.dumps(error))
                key_read.assert_not_called()

    def test_equivalent_absolute_options_do_not_replace_selected_profile_strings(self):
        cfg = self.named(queue=self.secondary["queue_dir"] + "//./",
                         key_file=self.secondary["key_file"], key_format="base64",
                         lenovo_python=r"c:\PYTHON\python.exe", lenovo_checkout="d:/WORK/secondary/",
                         shared_dell_dir=self.secondary["shared_dell_dir"],
                         shared_lenovo_dir=r"d:\SHARED\secondary", job_timeout=240)
        self.assertEqual(cfg["lenovo_checkout"], "D:/work/secondary")
        self.assertEqual(cfg["queue_dir"], self.secondary["queue_dir"])
        self.assertEqual(cfg["bridge_route"]["lenovo_python"], "C:/Python/python.exe")

    def test_expected_cwd_alias_controls_both_script_checkout_and_route_identity(self):
        self.secondary["expected_cwd"] = "E:/effective/worker"
        self.write_config()
        cfg = self.named(lenovo_checkout=r"e:\effective\WORKER")
        self.assertEqual(cfg["lenovo_checkout"], "E:/effective/worker")
        with self.assertRaises(TGitlabError) as caught:
            self.named(lenovo_checkout="D:/work/secondary")
        self.assertEqual(caught.exception.code, "bridge_target_conflict")

    def test_missing_and_relative_remote_settings_do_not_fall_back_to_environment(self):
        for value in (None, "python", "C:python.exe", r"\rooted-no-drive\python.exe"):
            with self.subTest(value=value):
                self.secondary["lenovo_python"] = value
                self.write_config()
                with mock.patch.dict(os.environ, {"T_GITLAB_LENOVO_PYTHON": "C:/valid/python.exe"}):
                    with self.assertRaises(TGitlabError) as caught:
                        self.named()
                self.assertEqual(caught.exception.code, "bridge_target_invalid")

    def test_saved_route_recovers_without_current_config_or_defaults(self):
        original = self.named()["bridge_route"]
        self.path.unlink()
        with mock.patch("t_gitlab.bridge_target.resolve_target_config") as resolver:
            cfg = bridge_cfg_from_args(self.args(target=None, config=None), operation={"bridge_route": original})
        resolver.assert_not_called()
        self.assertEqual(cfg["bridge_route"], original)
        self.assertEqual(cfg["bridge_target"], "secondary")

    def test_only_wait_and_poll_can_change_on_same_saved_route(self):
        original = self.named()["bridge_route"]
        preserved = copy.deepcopy(original)
        cfg = bridge_cfg_from_args(self.args(target=None, config=None, wait=10.0, poll=0.2),
                                   operation={"bridge_route": original})
        check_route(cfg, original)
        self.assertEqual((cfg["wait"], cfg["poll"]), (10.0, 0.2))
        self.assertEqual(original, preserved)
        with self.assertRaises(TGitlabError) as caught:
            bridge_cfg_from_args(self.args(target=None, config=None, job_timeout=300),
                                 operation={"bridge_route": original})
        self.assertEqual(caught.exception.code, "bridge_target_conflict")
        with self.assertRaises(TGitlabError):
            bridge_cfg_from_args(self.args(target=None, config=None, wait=0.01),
                                 operation={"bridge_route": original})

    def test_explicit_config_change_is_compared_to_saved_route_before_key_load(self):
        original = self.named()["bridge_route"]
        self.secondary["queue_dir"] = self.primary["queue_dir"]
        self.write_config()
        with mock.patch("t_lan.config.bridge.load_key") as key_read:
            with self.assertRaises(TGitlabError) as caught:
                bridge_cfg_from_args(self.args(target=None), operation={"bridge_route": original})
        self.assertEqual(caught.exception.code, "bridge_target_conflict")
        self.assertEqual(caught.exception.details["conflicting_fields"], ["queue_dir"])
        key_read.assert_not_called()
        restored = bridge_cfg_from_args(self.args(target=None, config=None), operation={"bridge_route": original})
        self.assertEqual(restored["queue_dir"], original["queue_dir"])

    def test_explicit_same_config_is_accepted_without_adopting_changed_wait_defaults(self):
        original = self.named()["bridge_route"]
        self.secondary["wait_seconds"] = 500
        self.write_config()
        cfg = bridge_cfg_from_args(self.args(target=None), operation={"bridge_route": original})
        self.assertEqual(cfg["wait"], 40.0)
        check_route(cfg, original)

    def test_other_target_is_rejected_without_loading_any_profile_on_resume(self):
        original = self.named()["bridge_route"]
        with mock.patch("t_gitlab.bridge_target.resolve_target_config") as resolver:
            with self.assertRaises(TGitlabError) as caught:
                resolve_named_bridge_config(self.args(target="primary"), stored_route=original)
        self.assertEqual(caught.exception.code, "bridge_target_conflict")
        resolver.assert_not_called()

    def test_direct_transport_cfg_change_cannot_hide_behind_unchanged_route_marker(self):
        cfg = self.named()
        original = copy.deepcopy(cfg["bridge_route"])
        cfg["queue_dir"] = self.primary["queue_dir"]
        with self.assertRaises(TGitlabError) as caught:
            check_route(cfg, original)
        self.assertEqual(caught.exception.code, "bridge_target_conflict")
        self.assertEqual(caught.exception.details["conflicting_fields"], ["queue_dir"])

    def test_parent_traversal_through_symlink_cannot_alias_another_queue(self):
        left, right = self.root / "left", self.root / "right"
        (left / "queue").mkdir(parents=True)
        (right / "leaf").mkdir(parents=True)
        (right / "queue").mkdir()
        try:
            (left / "link").symlink_to(right / "leaf", target_is_directory=True)
        except OSError:
            self.skipTest("Creating a directory symlink is unavailable on this host")
        self.secondary["queue_dir"] = str(left / "queue")
        self.write_config()
        cfg = self.named()
        original = copy.deepcopy(cfg["bridge_route"])
        cfg["queue_dir"] = str(left / "link" / ".." / "queue")
        self.assertNotEqual(Path(cfg["queue_dir"]).resolve(), Path(original["queue_dir"]).resolve())
        with self.assertRaises(TGitlabError) as caught:
            check_route(cfg, original)
        self.assertEqual(caught.exception.code, "bridge_route_invalid")
        with self.assertRaises(TGitlabError) as caught:
            self.named(queue=cfg["queue_dir"])
        self.assertEqual(caught.exception.code, "bridge_target_conflict")
        with self.assertRaises(TGitlabError) as caught:
            self.named(lenovo_checkout="D:/work/link/../secondary")
        self.assertEqual(caught.exception.code, "bridge_target_conflict")

    def test_malformed_snapshot_or_secret_fields_are_refused_without_echo(self):
        original = self.named()["bridge_route"]
        bad_routes = [None, {}, {**original, "key_content": self.key.decode()},
                      {**original, "queue_dir": "relative"}, {**original, "job_timeout": True},
                      {**original, "max_output": 262145}, {**original, "wait": float("inf")},
                      {**original, "target": "../other"}]
        for route in bad_routes:
            with self.subTest(route=route):
                with self.assertRaises(TGitlabError) as caught:
                    check_route(self.named(), route)
                self.assertEqual(caught.exception.code, "bridge_route_invalid")
                self.assertNotIn(self.key.decode(), json.dumps(caught.exception.to_dict()))

    def test_named_shared_directory_uses_selected_profile_even_with_legacy_environment(self):
        with mock.patch.dict(os.environ, {"T_GITLAB_SHARED_DELL_DIR": str(self.root / "wrong-share")}):
            shared = resolve_shared_dell_dir(self.args())
        self.assertEqual(shared, self.secondary["shared_dell_dir"])

    def test_named_key_uses_base64_loader_and_refuses_key_inside_shared_folder(self):
        self.assertEqual(_load_key_checked(self.named()), self.key)
        share = Path(self.secondary["shared_dell_dir"])
        share.mkdir()
        misplaced = share / "inside.key"
        misplaced.write_bytes(base64.b64encode(self.key))
        self.secondary["key_file"] = str(misplaced)
        self.write_config()
        with self.assertRaises(TGitlabError) as caught:
            _load_key_checked(self.named())
        self.assertEqual(caught.exception.code, "bridge_key_error")
        self.assertNotIn(self.key.decode(), json.dumps(caught.exception.to_dict()))
        self.assertNotIn(str(misplaced), json.dumps(caught.exception.to_dict()))

    def test_invalid_key_contents_and_malformed_config_are_not_echoed(self):
        secret = "not-a-token-prefix-but-private-key-material"
        Path(self.secondary["key_file"]).write_text(secret, encoding="ascii")
        with self.assertRaises(TGitlabError) as caught:
            _load_key_checked(self.named())
        self.assertEqual(caught.exception.code, "bridge_key_error")
        self.assertNotIn(secret, json.dumps(caught.exception.to_dict()))
        self.raw["schema"] = secret
        self.write_config()
        with self.assertRaises(TGitlabError) as caught:
            self.named()
        self.assertEqual(caught.exception.code, "bridge_target_invalid")
        self.assertNotIn(secret, json.dumps(caught.exception.to_dict()))

    def test_numeric_config_overflow_is_a_structured_refusal_before_key_read(self):
        for field in ("wait_seconds", "job_timeout_seconds", "max_output_bytes"):
            with self.subTest(field=field):
                previous = self.secondary[field]
                self.secondary[field] = 10 ** 400 if field == "wait_seconds" else float("inf")
                self.write_config()
                with mock.patch("t_lan.config.bridge.load_key") as key_read:
                    with self.assertRaises(TGitlabError) as caught:
                        self.named()
                self.assertEqual(caught.exception.code, "bridge_target_invalid")
                key_read.assert_not_called()
                self.secondary[field] = previous


if __name__ == "__main__":
    unittest.main()
