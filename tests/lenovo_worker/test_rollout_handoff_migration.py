"""Regression tests for legacy Lenovo receipt migration in rollout_handoff.pin_revision."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "lenovo_worker"))

import rollout_handoff
import operator_config


class RolloutHandoffMigrationTests(unittest.TestCase):
    def test_pin_revision_migrates_owned_legacy_lenovo_receipt_and_refuses_foreign(self) -> None:
        sha1 = "a" * 40
        sha2 = "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            checkout = root / "task-runner"
            checkout.mkdir()
            marker = root / "task-runner.worker-revision.json"

            # Foreign host ("dell") must be refused without overwriting.
            foreign = {
                "schema": "two-host-rollout-host/1",
                "host": "dell",
                "checkout": str(checkout),
                "head": sha1,
            }
            marker.write_text(json.dumps(foreign) + "\n", encoding="utf-8")
            with (
                mock.patch.object(rollout_handoff, "verify_published"),
                self.assertRaises(rollout_handoff.Refused) as ctx,
            ):
                rollout_handoff.pin_revision(checkout, sha2, marker)
            self.assertEqual(str(ctx.exception), "revision-marker-conflict")
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), foreign)

            # Different existing checkout must be refused without overwriting.
            other_checkout = root / "other-checkout"
            other_checkout.mkdir()
            other_marker = {
                "schema": rollout_handoff.REVISION_SCHEMA,
                "checkout": str(other_checkout),
                "head": sha1,
            }
            marker.write_text(json.dumps(other_marker) + "\n", encoding="utf-8")
            with (
                mock.patch.object(rollout_handoff, "verify_published"),
                self.assertRaises(rollout_handoff.Refused) as ctx_other,
            ):
                rollout_handoff.pin_revision(checkout, sha2, marker)
            self.assertEqual(str(ctx_other.exception), "revision-marker-conflict")
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), other_marker)

            # Drive-less rooted Windows path must be refused without overwriting.
            if os.name == "nt":
                driveless = {
                    "schema": rollout_handoff.REVISION_SCHEMA,
                    "checkout": str(checkout)[2:],
                    "head": sha1,
                }
                marker.write_text(json.dumps(driveless) + "\n", encoding="utf-8")
                with (
                    mock.patch.object(rollout_handoff, "verify_published"),
                    self.assertRaises(rollout_handoff.Refused) as ctx_dl,
                ):
                    rollout_handoff.pin_revision(checkout, sha2, marker)
                self.assertEqual(str(ctx_dl.exception), "revision-marker-conflict")
                self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), driveless)

            # Owned legacy Lenovo receipt for the same checkout must migrate cleanly.
            legacy = {
                "schema": "two-host-rollout-host/1",
                "host": "lenovo",
                "checkout": str(checkout),
                "head": sha1,
            }
            marker.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
            with (
                mock.patch.object(rollout_handoff, "verify_published"),
                mock.patch.object(rollout_handoff, "revision", return_value={"head": sha2}),
            ):
                res = rollout_handoff.pin_revision(checkout, sha2, marker)
            self.assertEqual(res["state"], "verified")
            self.assertEqual(res["head"], sha2)
            migrated = json.loads(marker.read_text(encoding="utf-8"))
            self.assertEqual(migrated["schema"], rollout_handoff.REVISION_SCHEMA)
            self.assertEqual(migrated["head"], sha2)

            # Owned legacy Lenovo receipt referencing checkout via junction/symlink must also migrate.
            alias = root / "checkout-alias"
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(alias), str(checkout)],
                    check=True,
                    capture_output=True,
                )
            else:
                alias.symlink_to(checkout, target_is_directory=True)
            legacy_alias = {
                "schema": "two-host-rollout-host/1",
                "host": "lenovo",
                "checkout": str(alias),
                "head": sha1,
            }
            marker.write_text(json.dumps(legacy_alias) + "\n", encoding="utf-8")
            with (
                mock.patch.object(rollout_handoff, "verify_published"),
                mock.patch.object(rollout_handoff, "revision", return_value={"head": sha2}),
            ):
                res_alias = rollout_handoff.pin_revision(checkout, sha2, marker)
            self.assertEqual(res_alias["state"], "verified")
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["head"], sha2)

    def test_operator_revision_refuses_when_updating_appears_during_read(self) -> None:
        sha1 = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            checkout = root / "task-runner"
            checkout.mkdir()
            marker = root / "task-runner.worker-revision.json"
            updating = Path(str(marker) + ".updating")
            marker.write_text(json.dumps({"schema": "lenovo-worker-revision/1", "head": sha1}), encoding="utf-8")

            real_lstat = Path.lstat
            state = {"moved": False}

            def racing_lstat(path_self: Path):
                # After the first .updating check sees ENOENT, simulate writer creating
                # .updating and moving marker to .bak right before marker.lstat().
                if path_self == marker and not state["moved"]:
                    state["moved"] = True
                    updating.write_text("123\n", encoding="utf-8")
                    marker.rename(root / "task-runner.worker-revision.json.bak")
                return real_lstat(path_self)

            def fake_git(cmd, **_kwargs):
                args = cmd[3:]
                if args == ["rev-parse", "--show-toplevel"]:
                    return subprocess.CompletedProcess(cmd, 0, str(checkout) + "\n", "")
                if args == ["rev-parse", "--verify", "HEAD"]:
                    return subprocess.CompletedProcess(cmd, 0, sha1 + "\n", "")
                if args == ["symbolic-ref", "--short", "HEAD"]:
                    return subprocess.CompletedProcess(cmd, 0, "main\n", "")
                if args == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, sha1 + "\n", "")

            with (
                mock.patch.object(operator_config.subprocess, "run", side_effect=fake_git),
                mock.patch.object(Path, "lstat", racing_lstat),
                self.assertRaises(operator_config.Refused) as ctx,
            ):
                operator_config.revision(checkout)
            self.assertEqual(str(ctx.exception), "rollout-stale")


if __name__ == "__main__":
    unittest.main()
