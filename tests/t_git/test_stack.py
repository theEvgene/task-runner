"""Disposable Git stacks."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git.errors import TGitError
from t_git.stack import inspect, plan, prepare, verify_artifact
from t_git.stack_git import Git


class StackFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source with spaces"
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                         "GIT_AUTHOR_NAME": "Fixture Author", "GIT_AUTHOR_EMAIL": "author@example.invalid",
                         "GIT_AUTHOR_DATE": "1700000000 +0000", "GIT_COMMITTER_NAME": "Fixture Committer",
                         "GIT_COMMITTER_EMAIL": "committer@example.invalid", "GIT_COMMITTER_DATE": "1700000000 +0000"})
        self.run_git("init", "--quiet", "-b", "main")
        self.base = self.commit("base.txt", "base\n", "base")
        self.run_git("checkout", "--quiet", "-b", "parent")

    def run_git(self, *args, repo=None, data=None):
        proc = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
                               "-c", f"core.hooksPath={os.devnull}", "-C", str(repo or self.repo), *args],
                              input=data, capture_output=True, env=self.env, check=True)
        return proc.stdout.decode("utf-8").strip()

    def commit(self, path, content, message):
        target = self.repo / path
        target.write_bytes(content.encode("utf-8"))
        self.run_git("add", "--", path)
        self.run_git("commit", "--quiet", "-m", message)
        return self.run_git("rev-parse", "HEAD")


class StackByteTests(StackFixture):
    def test_binary_and_crlf_deltas_are_preserved_byte_for_byte(self):
        binary = b"\x00\x01binary\xff\xfe\r\n"
        text = b"first\r\nsecond\r\n"
        (self.repo / "binary.dat").write_bytes(binary)
        (self.repo / "crlf.txt").write_bytes(text)
        self.run_git("add", "--", "binary.dat", "crlf.txt")
        self.run_git("commit", "--quiet", "-m", "binary and CRLF payloads")
        head = self.run_git("rev-parse", "HEAD")
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("new-base.txt", "fresh\n", "advance base")
        cfg = {
            "schema": "t-git-stack-config/1", "repo": str(self.repo),
            "base": {"ref": "refs/heads/main", "sha": fresh},
            "branches": [{"ref": "refs/heads/parent", "head_sha": head,
                          "parent_ref": "refs/heads/main", "parent_sha": self.base}],
            "rewrite": {"kind": "rebase", "refs": ["refs/heads/parent"]},
        }
        result = prepare(cfg, self.root / "artifact")
        staged = Git(Path(result["artifact"]["repo"]))
        tip = result["artifact"]["updates"][0]["new_sha"]
        self.assertEqual(staged.run("show", f"{tip}:binary.dat")[1], binary)
        self.assertEqual(staged.run("show", f"{tip}:crlf.txt")[1], text)


class StackTests(StackFixture):
    def setUp(self):
        super().setUp()
        self.a = self.commit("a.txt", "A\n", "first")
        self.b = self.commit("b.txt", "B\n", "second")
        self.c = self.commit("c.txt", "C\n", "third, unselected suffix")
        self.run_git("checkout", "--quiet", "-b", "child")
        self.child = self.commit("child.txt", "child\n", "child")
        self.config = {
            "schema": "t-git-stack-config/1", "repo": str(self.repo),
            "base": {"ref": "refs/heads/main", "sha": self.base},
            "branches": [
                {"ref": "refs/heads/child", "head_sha": self.child,
                 "parent_ref": "refs/heads/parent", "parent_sha": self.c},
                {"ref": "refs/heads/parent", "head_sha": self.c,
                 "parent_ref": "refs/heads/main", "parent_sha": self.base},
            ],
        }

    def squash(self, descendants=None):
        cfg = copy.deepcopy(self.config)
        cfg["rewrite"] = {"kind": "squash", "ref": "refs/heads/parent",
                          "commits": [self.a, self.b], "parent_sha": self.base,
                          "message": "One intentional change\n"}
        if descendants is not None:
            cfg["rewrite"]["descendants"] = descendants
        return cfg

    def rebase(self):
        cfg = copy.deepcopy(self.config)
        cfg["rewrite"] = {"kind": "rebase", "refs": ["refs/heads/parent", "refs/heads/child"]}
        return cfg

    def source_state(self):
        return {"refs": self.run_git("show-ref"), "head": self.run_git("rev-parse", "HEAD"),
                "status": self.run_git("status", "--porcelain=v1", "--untracked-files=all"),
                "index": hashlib.sha256((self.repo / ".git/index").read_bytes()).hexdigest(),
                "config": (self.repo / ".git/config").read_bytes(),
                "files": {str(path.relative_to(self.repo)): path.read_bytes()
                          for path in self.repo.iterdir() if path.is_file()}}

    def error(self, code, function, *args):
        with self.assertRaises(TGitError) as caught:
            function(*args)
        self.assertEqual(caught.exception.code, code, caught.exception.to_dict())
        return caught.exception

    def test_inspect_orders_explicit_dependencies_and_reports_stale_parent(self):
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("new-base.txt", "new base\n", "advance base")
        self.config["base"]["sha"] = fresh
        before = self.source_state()
        result = inspect(self.config)
        self.assertEqual([node["ref"] for node in result["branches"]],
                         ["refs/heads/parent", "refs/heads/child"])
        self.assertEqual(result["stale_refs"], ["refs/heads/parent"])
        self.assertEqual(result["needs_rebase_refs"], ["refs/heads/parent", "refs/heads/child"])
        self.assertTrue(result["branches"][1]["stale_parent_dependency"])
        self.assertEqual(result["branches"][0]["current_parent_sha"], fresh)
        self.assertTrue(result["read_only"])
        self.assertFalse(result["published"])
        self.assertEqual(before, self.source_state())

    def test_head_drift_reports_both_shas(self):
        self.config["branches"][0]["head_sha"] = self.b
        error = self.error("stack-head-drift", inspect, self.config)
        self.assertEqual(error.details["expected_sha"], self.b)
        self.assertEqual(error.details["observed_sha"], self.child)

    def test_cycle_is_rejected(self):
        self.config["branches"][1]["parent_ref"] = "refs/heads/child"
        self.error("stack-cycle", inspect, self.config)

    def test_missing_and_duplicate_parents_do_not_guess_by_name(self):
        cfg = copy.deepcopy(self.config)
        cfg["branches"][0]["parent_ref"] = "refs/heads/unknown"
        self.error("stack-parent-missing", inspect, cfg)
        cfg = copy.deepcopy(self.config)
        cfg["branches"].append(copy.deepcopy(cfg["branches"][0]))
        self.error("stack-duplicate-ref", inspect, cfg)

    def test_parent_anchor_must_be_real_ancestor(self):
        self.config["branches"][1]["parent_sha"] = self.child
        self.error("stack-anchor-not-ancestor", inspect, self.config)

    def test_squash_plan_has_selected_commits_exact_leases_and_unselected_child(self):
        before = self.source_state()
        result = plan(self.squash())
        self.assertEqual(result["selection"]["commits"], [self.a, self.b])
        self.assertEqual(result["leases"], [{"ref": "refs/heads/parent", "expected_old_sha": self.c}])
        self.assertEqual(result["unselected_descendants"], ["refs/heads/child"])
        self.assertEqual(before, self.source_state())
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [self.repo.name])

    def test_squash_preserves_parent_final_tree_and_unselected_suffix(self):
        before = self.source_state()
        result = prepare(self.squash(), self.root / "artifact")
        artifact = verify_artifact(result["artifact_path"], result["artifact_sha256"])
        update = artifact["updates"][0]
        staged = Git(Path(artifact["repo"]))
        new_chain = staged.linear(self.base, update["new_sha"])
        self.assertEqual(len(new_chain), 2)
        self.assertEqual(staged.commit(new_chain[0])["parents"], [self.base])
        self.assertEqual(staged.commit(new_chain[0])["tree"], Git(self.repo).commit(self.b)["tree"])
        self.assertEqual(staged.commit(new_chain[1])["message"], Git(self.repo).commit(self.c)["message"])
        self.assertEqual(staged.commit(update["new_sha"])["tree"], Git(self.repo).commit(self.c)["tree"])
        self.assertEqual(update["expected_old_sha"], self.c)
        self.assertTrue(update["tree_unchanged"])
        self.assertFalse(result["published"])
        self.assertTrue(result["preparation_only"])
        self.assertEqual(before, self.source_state())
        self.assertEqual(self.run_git("remote", repo=Path(artifact["repo"])), "")

    def test_squash_reparents_only_explicit_child_and_preserves_its_tree(self):
        result = prepare(self.squash(["refs/heads/child"]), self.root / "artifact")
        artifact = result["artifact"]
        parent, child = artifact["updates"]
        self.assertEqual(child["new_base_sha"], parent["new_sha"])
        self.assertEqual(Git(Path(artifact["repo"])).commit(child["new_sha"])["parents"], [parent["new_sha"]])
        self.assertEqual(child["tree_before"], child["tree_after"])
        self.assertEqual(artifact["unselected_descendants"], [])
        self.assertEqual(self.run_git("rev-parse", "refs/heads/child"), self.child)

    def test_squash_is_deterministic_for_same_selection_and_preserves_authorship(self):
        first = prepare(self.squash(), self.root / "first")["artifact"]["updates"][0]
        second = prepare(self.squash(), self.root / "second")["artifact"]["updates"][0]
        self.assertEqual(first["new_sha"], second["new_sha"])
        prepared = Git(self.root / "first/repo").commit(first["proof"]["squash_sha"])
        original = Git(self.repo).commit(self.a)
        self.assertEqual(prepared["identity"], original["identity"])

    def test_nonconsecutive_or_reverse_selection_is_refused_before_storage(self):
        for selected in ([self.a, self.c], [self.b, self.a], [self.a, self.a]):
            cfg = self.squash()
            cfg["rewrite"]["commits"] = selected
            self.error("stack-nonconsecutive-selection", prepare, cfg, self.root / "artifact")
            self.assertFalse((self.root / "artifact").exists())

    def test_squash_wrong_parent_is_refused_before_storage(self):
        cfg = self.squash()
        cfg["rewrite"]["parent_sha"] = self.a
        self.error("stack-parent-drift", prepare, cfg, self.root / "artifact")
        self.assertFalse((self.root / "artifact").exists())

    def test_rebase_preserves_each_layer_and_uses_rewritten_parent(self):
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("new-base.txt", "new base\n", "advance main")
        self.config["base"]["sha"] = fresh
        before = self.source_state()
        result = prepare(self.rebase(), self.root / "artifact")
        parent, child = result["artifact"]["updates"]
        staged = Path(result["artifact"]["repo"])
        self.assertEqual(parent["new_base_sha"], fresh)
        self.assertEqual(child["new_base_sha"], parent["new_sha"])
        self.assertEqual(self.run_git("show", f"{child['new_sha']}:new-base.txt", repo=staged), "new base")
        self.assertEqual(self.run_git("show", f"{child['new_sha']}:child.txt", repo=staged), "child")
        self.assertEqual(len(parent["proof"]["replayed"]), 3)
        self.assertEqual(len(child["proof"]["replayed"]), 1)
        self.assertEqual(before, self.source_state())

    def test_conflicting_rebase_cleans_owned_storage_and_never_touches_source(self):
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("a.txt", "conflicting main addition\n", "conflicting base")
        self.config["base"]["sha"] = fresh
        before = self.source_state()
        self.error("stack-rebase-conflict", prepare, self.rebase(), self.root / "artifact")
        self.assertFalse((self.root / "artifact").exists())
        self.assertEqual(before, self.source_state())

    def test_already_applied_nonempty_change_cannot_disappear_in_rebase(self):
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("a.txt", "A\n", "already applied")
        self.config["base"]["sha"] = fresh
        before = self.source_state()
        self.error("stack-delta-mismatch", prepare, self.rebase(), self.root / "artifact")
        self.assertFalse((self.root / "artifact").exists())
        self.assertEqual(before, self.source_state())

    def test_dirty_source_is_visible_to_inspect_and_blocks_preparation(self):
        (self.repo / "untracked.txt").write_text("do not delete", encoding="utf-8")
        before = self.source_state()
        self.assertFalse(inspect(self.config)["worktree_clean"])
        self.error("stack-dirty-worktree", prepare, self.squash(), self.root / "artifact")
        self.assertEqual(before, self.source_state())

    def test_source_nested_directory_and_output_inside_source_refuse(self):
        nested = self.repo / "nested"
        nested.mkdir()
        cfg = self.squash()
        cfg["repo"] = str(nested)
        self.error("stack-repo-root-required", prepare, cfg, self.root / "artifact")
        self.error("stack-artifact-inside-source", prepare, self.squash(), self.repo / "artifact")

    def test_existing_directory_and_partial_artifact_never_reused_or_removed(self):
        output = self.root / "artifact"
        output.mkdir()
        (output / "keep.txt").write_text("foreign", encoding="utf-8")
        self.error("stack-artifact-exists", prepare, self.squash(), output)
        self.assertEqual((output / "keep.txt").read_text(), "foreign")
        self.error("stack-artifact-unavailable", verify_artifact, output, "a" * 64)

    def test_completed_artifact_is_resumed_read_only_with_saved_digest(self):
        result = prepare(self.squash(), self.root / "artifact")
        before = self.source_state()
        raw = Path(result["artifact_path"]).read_bytes()
        self.error("stack-artifact-exists", prepare, self.squash(), self.root / "artifact")
        self.assertEqual(verify_artifact(result["artifact_path"], result["artifact_sha256"]), result["artifact"])
        self.assertEqual(raw, Path(result["artifact_path"]).read_bytes())
        self.assertEqual(before, self.source_state())

    def test_manifest_request_and_ref_tampering_are_detected(self):
        result = prepare(self.squash(), self.root / "artifact")
        path = Path(result["artifact_path"])
        raw = path.read_bytes()
        path.write_bytes(raw + b" ")
        self.error("stack-artifact-digest-mismatch", verify_artifact, path, result["artifact_sha256"])
        path.write_bytes(raw)
        request = path.parent / "request.json"
        saved = request.read_bytes()
        request.write_text("{}", encoding="utf-8")
        self.error("stack-artifact-invalid", verify_artifact, path, result["artifact_sha256"])
        request.write_bytes(saved)
        self.run_git("update-ref", "refs/heads/parent", self.a, repo=Path(result["artifact"]["repo"]))
        self.error("stack-artifact-ref-drift", verify_artifact, path, result["artifact_sha256"])

    def test_failed_manifest_commit_leaves_no_reusable_artifact(self):
        before = self.source_state()
        with patch("t_git.stack_prepare.os.replace", side_effect=OSError("fixture disk failure")):
            self.error("stack-artifact-write-failed", prepare, self.squash(), self.root / "artifact")
        self.assertFalse((self.root / "artifact").exists())
        self.assertEqual(before, self.source_state())

    def test_git_environment_cannot_redirect_reads_or_writes_to_another_repo(self):
        before = self.source_state()
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "foreign"),
                                     "GIT_WORK_TREE": str(self.root / "foreign"),
                                     "GIT_INDEX_FILE": str(self.root / "foreign-index")}):
            result = prepare(self.squash(), self.root / "artifact")
        self.assertTrue(result["ok"])
        self.assertEqual(before, self.source_state())
        self.assertFalse((self.root / "foreign-index").exists())

    def test_rebase_tolerates_shifted_hunk_positions_in_same_text_file(self):
        self.run_git("checkout", "--quiet", "main")
        base = self.commit("lines.txt", "one\ntwo\nthree\n", "base lines")
        self.run_git("checkout", "--quiet", "-b", "lines")
        head = self.commit("lines.txt", "one\ntwo\nthree\nfour\n", "append four")
        self.run_git("checkout", "--quiet", "main")
        fresh = self.commit("lines.txt", "zero\none\ntwo\nthree\n", "prepend zero")
        cfg = {"schema": "t-git-stack-config/1", "repo": str(self.repo),
               "base": {"ref": "refs/heads/main", "sha": fresh},
               "branches": [{"ref": "refs/heads/lines", "head_sha": head,
                             "parent_ref": "refs/heads/main", "parent_sha": base}],
               "rewrite": {"kind": "rebase", "refs": ["refs/heads/lines"]}}
        result = prepare(cfg, self.root / "artifact")
        staged = Git(Path(result["artifact"]["repo"]))
        tip = result["artifact"]["updates"][0]["new_sha"]
        self.assertEqual(staged.run("show", f"{tip}:lines.txt")[1], b"zero\none\ntwo\nthree\nfour\n")

    def test_merge_commit_selection_is_refused_before_any_preparation(self):
        self.run_git("checkout", "--quiet", "-b", "side", self.base)
        self.commit("side.txt", "side\n", "side")
        self.run_git("checkout", "--quiet", "parent")
        self.run_git("merge", "--quiet", "--no-ff", "side", "-m", "merge side")
        self.config["branches"][1]["head_sha"] = self.run_git("rev-parse", "HEAD")
        self.error("stack-nonlinear-range", prepare, self.rebase(), self.root / "artifact")
        self.assertFalse((self.root / "artifact").exists())

    def test_moving_source_pin_during_prepare_is_not_rolled_back_or_published(self):
        from t_git.stack_model import verify_pins

        def move_and_verify(config, git):
            self.run_git("update-ref", "refs/heads/parent", self.a)
            return verify_pins(config, git)

        with patch("t_git.stack_prepare.verify_pins", side_effect=move_and_verify):
            self.error("stack-head-drift", prepare, self.squash(), self.root / "artifact")
        self.assertEqual(self.run_git("rev-parse", "refs/heads/parent"), self.a)
        self.assertFalse((self.root / "artifact").exists())

    def test_prepared_worktree_edits_are_detected_before_consumption(self):
        result = prepare(self.squash(), self.root / "artifact")
        (Path(result["artifact"]["repo"]) / "a.txt").write_text("external change", encoding="utf-8")
        self.error("stack-artifact-dirty", verify_artifact, result["artifact_path"], result["artifact_sha256"])

    def test_external_clean_filter_from_local_include_is_refused_before_status(self):
        marker = self.repo / "filter-ran.txt"
        script = self.root / "filter.py"
        script.write_text("import pathlib, sys\npathlib.Path('filter-ran.txt').write_text('side effect')\n"
                          "sys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
        included = self.root / "filters.gitconfig"
        subprocess.run(["git", "config", "--file", str(included), "filter.fixture.clean",
                        f'"{sys.executable}" "{script}"'], check=True, env=self.env)
        self.run_git("config", "include.path", str(included))
        (self.repo / ".git/info/attributes").write_text("a.txt filter=fixture\n", encoding="utf-8")
        # An index refresh would now call the filter despite the identical bytes.
        (self.repo / "a.txt").write_bytes(b"A\n")
        self.error("stack-external-filter", plan, self.squash())
        self.error("stack-external-filter", inspect, self.config)
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "artifact").exists())

    def test_linked_worktree_cannot_put_artifact_in_shared_git_directory(self):
        linked = self.root / "linked"
        self.run_git("worktree", "add", "--quiet", "--detach", str(linked), self.child)
        cfg = self.squash()
        cfg["repo"] = str(linked)
        forbidden = self.repo / ".git/foreign-artifact"
        self.error("stack-artifact-inside-source", prepare, cfg, forbidden)
        self.assertFalse(forbidden.exists())

    def test_submodule_cannot_run_its_clean_filter_during_source_inspection(self):
        self.run_git("-c", "protocol.file.allow=always", "submodule", "add", "--quiet",
                     str(self.repo), "module")
        self.run_git("commit", "--quiet", "-am", "add submodule")
        self.config["branches"][0]["head_sha"] = self.run_git("rev-parse", "HEAD")
        module = self.repo / "module"
        self.run_git("config", "filter.fixture.clean", "touch filter-ran.txt; cat", repo=module)
        attributes = self.repo / ".git/modules/module/info/attributes"
        attributes.write_text("a.txt filter=fixture\n", encoding="utf-8")
        (module / "a.txt").write_bytes(b"A\n")
        self.error("stack-submodule-worktree", inspect, self.config)
        self.assertFalse((module / "filter-ran.txt").exists())


if __name__ == "__main__":
    unittest.main()
