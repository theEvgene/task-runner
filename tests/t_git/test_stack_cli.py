"""Public stack commands run from an unrelated cwd and expose real Git evidence."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.stack import verify_artifact


class StackCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.other = self.root / "unrelated cwd"
        self.other.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                         "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                         "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
        self.git("init", "--quiet", "-b", "main")
        self.base = self.commit("base", "base")
        self.git("checkout", "--quiet", "-b", "topic")
        self.first = self.commit("first", "first")
        self.tip = self.commit("second", "second")
        self.config = {
            "schema": "t-git-stack-config/1", "repo": str(self.repo),
            "base": {"ref": "refs/heads/main", "sha": self.base},
            "branches": [{"ref": "refs/heads/topic", "head_sha": self.tip,
                          "parent_ref": "refs/heads/main", "parent_sha": self.base}],
            "rewrite": {"kind": "squash", "ref": "refs/heads/topic",
                        "commits": [self.first, self.tip], "parent_sha": self.base,
                        "message": "Squash selected changes"},
        }
        self.config_file = self.root / "stack.json"
        self.write_config()
        self.artifact = self.root / "artifact"
        self.log = self.root / "calls.jsonl"

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        proc = subprocess.run(["git", "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
                               "-C", str(self.repo), *args], env=self.env,
                              capture_output=True, check=True, text=True, encoding="utf-8")
        return proc.stdout.strip()

    def commit(self, name, content):
        (self.repo / name).write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        self.git("commit", "--quiet", "-m", name)
        return self.git("rev-parse", "HEAD")

    def write_config(self):
        self.config_file.write_text(json.dumps(self.config), encoding="utf-8")

    def cli(self, *args):
        proc = subprocess.run([sys.executable, str(ROOT / "scripts/t-git.py"), *args,
                               "--log-file", str(self.log)], cwd=self.other, env=self.env,
                              capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.stderr, "", proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)
        return proc.returncode, json.loads(proc.stdout)

    def test_help_discovers_local_preparation_and_no_publication_boundary(self):
        code, result = self.cli("stack-prepare", "--help", "--json")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["command"]["supports_plan"])
        self.assertEqual(result["command"]["kind"], "local")
        self.assertTrue(any("publish" in text for text in result["command"]["constraints"]))
        self.assertIn("--artifact-dir", {item["name"] for item in result["command"]["options"]})

    def test_publish_help_exposes_write_intent_and_reviewed_digest(self):
        code, result = self.cli("stack-publish", "--help", "--json")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["command"]["kind"], "write")
        self.assertTrue(result["command"]["supports_plan"])
        names = {item["name"] for item in result["command"]["options"]}
        self.assertLessEqual({"--config", "--op-id", "--plan-sha256", "--state-dir"}, names)
        self.assertTrue(any("publish-rewrite" in text
                            for text in result["command"]["constraints"]))
        self.assertTrue(any("unknown" in text for text in result["command"]["constraints"]))

    def test_publish_requires_an_absolute_intent_config(self):
        code, result = self.cli("stack-publish", "--config", "stack.json", "--plan")
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "invalid_config")

    def test_publish_apply_requires_an_explicit_operation_id(self):
        intent = self.root / "publish.json"
        intent.write_text(json.dumps({
            "schema": "t-git-stack-publish/1", "artifact_dir": str(self.artifact),
            "artifact_sha256": "a" * 64, "pair_config_file": str(self.root / "pairs.json"),
            "authorize": ["publish-rewrite"]}), encoding="utf-8")
        code, result = self.cli("stack-publish", "--config", str(intent),
                                "--plan-sha256", "b" * 64)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "missing_op_id")
        # A plan stays a read-only preview and may generate its own event ID.
        _, planned = self.cli("stack-publish", "--config", str(intent), "--plan")
        self.assertNotEqual(planned.get("error", {}).get("code"), "missing_op_id")

    def test_inspect_reads_pins_from_unrelated_cwd(self):
        before = self.git("show-ref")
        code, result = self.cli("stack-inspect", "--config", str(self.config_file))
        self.assertEqual(code, 0, result)
        self.assertTrue(result["read_only"])
        self.assertEqual(result["branches"][0]["head_sha"], self.tip)
        self.assertFalse(result["published"])
        self.assertEqual(before, self.git("show-ref"))

    def test_plan_proves_selection_without_creating_artifact(self):
        code, result = self.cli("stack-prepare", "--config", str(self.config_file),
                                "--artifact-dir", str(self.artifact), "--plan")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["planned"])
        self.assertEqual(result["selection"]["commits"], [self.first, self.tip])
        self.assertFalse(self.artifact.exists())
        self.assertEqual(self.git("rev-parse", "refs/heads/topic"), self.tip)

    def test_prepare_emits_verifiable_artifact_without_changing_user_branch(self):
        code, result = self.cli("stack-prepare", "--config", str(self.config_file),
                                "--artifact-dir", str(self.artifact))
        self.assertEqual(code, 0, result)
        self.assertTrue(result["preparation_only"])
        self.assertFalse(result["published"])
        artifact = verify_artifact(result["artifact_path"], result["artifact_sha256"])
        self.assertTrue(artifact["updates"][0]["tree_unchanged"])
        self.assertEqual(artifact["updates"][0]["expected_old_sha"], self.tip)
        self.assertEqual(self.git("rev-parse", "refs/heads/topic"), self.tip)
        self.assertEqual(self.git("status", "--porcelain"), "")
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(events[-1]["command"], "stack-prepare")
        code, verified = self.cli("stack-verify", "--artifact-dir", str(self.artifact),
                                  "--artifact-sha256", result["artifact_sha256"])
        self.assertEqual(code, 0, verified)
        self.assertEqual(verified["artifact"], artifact)
        self.assertFalse(verified["published"])
        self.assertEqual(verified["artifact_sha256"], result["artifact_sha256"])
        code, refusal = self.cli("stack-prepare", "--config", str(self.config_file),
                                 "--artifact-dir", str(self.artifact))
        self.assertEqual(code, 4, refusal)
        self.assertEqual(refusal["error"]["code"], "stack-artifact-exists")

    def test_missing_artifact_path_is_structured_invalid_input(self):
        code, result = self.cli("stack-prepare", "--config", str(self.config_file))
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "missing_artifact_dir")

    def test_stale_head_is_structured_conflict_with_both_shas(self):
        self.config["branches"][0]["head_sha"] = self.first
        self.write_config()
        code, result = self.cli("stack-prepare", "--config", str(self.config_file),
                                "--artifact-dir", str(self.artifact))
        self.assertEqual(code, 4, result)
        self.assertEqual(result["error"]["code"], "stack-head-drift")
        self.assertEqual(result["error"]["details"]["expected_sha"], self.first)
        self.assertEqual(result["error"]["details"]["observed_sha"], self.tip)
        self.assertFalse(self.artifact.exists())

    def test_verify_requires_original_digest_and_refuses_modified_manifest(self):
        code, result = self.cli("stack-prepare", "--config", str(self.config_file),
                                "--artifact-dir", str(self.artifact))
        self.assertEqual(code, 0, result)
        code, refused = self.cli("stack-verify", "--artifact-dir", str(self.artifact))
        self.assertEqual(code, 2, refused)
        self.assertEqual(refused["error"]["code"], "stack-artifact-digest-required")
        manifest_path = self.artifact / "manifest.json"
        manifest_path.write_bytes(manifest_path.read_bytes() + b" ")
        code, refused = self.cli("stack-verify", "--artifact-dir", str(self.artifact),
                                 "--artifact-sha256", result["artifact_sha256"])
        self.assertEqual(code, 4, refused)
        self.assertEqual(refused["error"]["code"], "stack-artifact-digest-mismatch")


if __name__ == "__main__":
    unittest.main()
