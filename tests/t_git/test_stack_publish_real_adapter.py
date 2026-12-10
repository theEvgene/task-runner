"""Stack apply through real pair configuration, adapter, journal and delivery planner.

Only external provider responses and the final signed driver invocation are
doubled. Local artifact preparation, selection, and object imports use Git.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from stack_publish_fixtures import Fixture
from t_git import stack_publish
from t_git.errors import TGitError
from t_git.pair_adapter import PairAdapter


class RealAdapterPublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fx = Fixture(self.root)
        self.repo = self.fx.repo
        self.github_url = "https://github.example/org/repo"
        self.gitlab_url = "https://gitlab.example/team/repo/-/merge_requests/"
        self.remote = "fixture"
        self.fx.git("remote", "add", self.remote, self.github_url + ".git")
        self.mapping = self.write("mapping.json", {
            "version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/team/repo": "org/repo"}})
        self.bridge = self.write("bridge.json", {
            "schema": "task-runner/lan-targets/1", "targets": {"lenovo": {
                "queue_dir": str(self.root / "queue"), "key_file": str(self.root / "key"),
                "key_format": "raw", "lenovo_checkout": r"C:\task-runner",
                "lenovo_python": r"C:\Python\python.exe",
                "shared_dell_dir": str(self.root / "share"),
                "shared_lenovo_dir": r"C:\share"}}})
        self.nodes = self.fx.config["branches"]
        self.heads = {side: {"main": self.fx.main, "a": self.fx.a_tip,
                             "b": self.fx.b_tip} for side in ("github", "gitlab")}
        self.updates = {u["ref"].removeprefix("refs/heads/"): u
                        for u in self.fx.manifest["updates"]}
        self.configs = {}
        self.paths = {}
        self.calls = []
        self.writes = []
        self.delivery_configs = []
        for i, node in enumerate(self.nodes, 1):
            branch = node["ref"].removeprefix("refs/heads/")
            target = node["parent_ref"].removeprefix("refs/heads/")
            config = {"schema": "t-git-pair/1", "github_pr": f"{self.github_url}/pull/{i}",
                      "gitlab_mr": self.gitlab_url + str(i), "mapping_file": self.mapping,
                      "repo": str(self.repo), "source_branch": branch, "target_branch": target,
                      "bridge_config": self.bridge, "bridge_target": "lenovo", "authorize": [],
                      "github_remote": self.remote, "delivery": {
                          "lenovo_checkout": r"C:\mirror", "lenovo_worktree": r"C:\worktree",
                          "receipt_dir": str(self.root / "receipts"), "dialect": "powershell"}}
            self.configs[branch] = config
            self.paths[node["ref"]] = self.write(branch + ".json", config)
        links = self.write("links.json", {"schema": "t-git-stack-pairs/1", "pairs": self.paths})
        self.intent = stack_publish.load_config({
            "schema": "t-git-stack-publish/1", "artifact_dir": str(self.root / "artifact"),
            "artifact_sha256": self.fx.digest, "pair_config_file": links,
            "state_dir": str(self.root / "state"), "authorize": ["publish-rewrite"]})

    def write(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def row(self, side, i):
        branch, parent = ("a", "main") if i == 1 else ("b", "a")
        return {"url": self.gitlab_url + str(i), "number": i, "project": "team/repo",
                "state": "open", "source_branch": branch, "target_branch": parent,
                "head_sha": self.heads[side][branch], "source_sha": self.heads[side][branch],
                "target_sha": self.heads[side][parent], "merge_sha": None,
                "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}

    def http(self, body):
        return 0, "HTTP/1.1 200 OK\r\n\r\n" + json.dumps(body), ""

    def runner(self, argv):
        self.calls.append(argv)
        if argv[:3] == ["gh", "repo", "view"]:
            return 0, json.dumps({"url": self.github_url, "visibility": "PRIVATE",
                                  "nameWithOwner": "org/repo"}), ""
        if argv[:2] == ["gh", "api"]:
            self.assertEqual(argv[argv.index("--method") + 1], "GET")
            endpoint = argv[argv.index("--method") + 2]
            if "/pulls/" in endpoint:
                i = int(endpoint.rsplit("/", 1)[1])
                row = self.row("github", i)
                repo = {"private": True, "full_name": "org/repo", "html_url": self.github_url}
                return self.http({"html_url": f"{self.github_url}/pull/{i}", "number": i,
                                  "state": "open", "merged": False, "draft": False,
                                  "title": "fixture", "body": "",
                                  "head": {"ref": row["source_branch"], "sha": row["head_sha"], "repo": repo},
                                  "base": {"ref": row["target_branch"], "sha": row["target_sha"], "repo": repo}})
            branch = endpoint.rsplit("/", 1)[1]
            return self.http({"ref": "refs/heads/" + branch,
                              "object": {"type": "commit", "sha": self.heads["github"][branch]}})
        if len(argv) > 1 and Path(argv[1]).name == "t-gitlab.py":
            self.assertEqual(argv[2], "source-identity")
            self.assertIn("--pair-state", argv)
            url = argv[argv.index("--url") + 1]
            row = self.row("gitlab", int(url.rsplit("/", 1)[1]))
            return 0, json.dumps({"schema": "t-gitlab-pair-state/1", "ok": True,
                                  "mr_url": url, "snapshot": row}), ""
        if len(argv) > 1 and Path(argv[1]).name == "branch_push.py":
            config = json.loads(Path(argv[argv.index("--config") + 1]).read_text(encoding="utf-8"))
            branch = config["branch"]
            update = self.updates[branch]
            self.assertEqual(config["expected_remote_sha"], self.heads["gitlab"][branch])
            self.assertEqual(config["base"], self.heads["gitlab"][config["target_branch"]])
            self.assertEqual(config["rewrite"]["tree_sha"], update["tree_after"])
            self.assertEqual(config["rewrite"]["expected_old_sha"], update["expected_old_sha"])
            self.assertEqual(config["history"], "rewritten")
            self.assertEqual(config["lenovo_checkout"], self.configs[branch]["delivery"]["lenovo_checkout"])
            self.assertEqual(config["lenovo_worktree"], self.configs[branch]["delivery"]["lenovo_worktree"])
            self.delivery_configs.append(config)
            self.writes.append((branch, "gitlab"))
            self.heads["gitlab"][branch] = config["commit"]
            return 0, json.dumps({"outcome": "published", "branch": branch, "sha": config["commit"],
                                  "operationId": config["operation_id"], "dispatchState": "attempted",
                                  "jobId": "fixture-job"}), ""
        self.assertEqual(argv[0], "git", argv)
        if "push" in argv:
            new, ref = argv[-1].split(":", 1)
            branch = ref.removeprefix("refs/heads/")
            self.assertEqual(argv[-2], self.remote)
            self.assertIn(f"--force-with-lease={ref}:{self.heads['github'][branch]}", argv)
            self.assertEqual(new, self.updates[branch]["new_sha"])
            self.fx.git("cat-file", "-e", new + "^{commit}")
            self.writes.append((branch, "github"))
            self.heads["github"][branch] = new
            return 0, "", ""
        proc = subprocess.run(argv, env=self.fx.env, capture_output=True,
                              text=True, encoding="utf-8", check=False)
        return proc.returncode, proc.stdout, proc.stderr

    def test_apply_real_pair_adapter_and_external_dispatch(self):
        adapter = PairAdapter(self.paths["refs/heads/a"], "stack-publish", self.runner)
        self.assertEqual(adapter.config["github_remote"], self.remote)
        self.assertEqual(adapter.config["delivery"], self.configs["a"]["delivery"])
        # The read-only consumer can use the same file, without publishing.
        PairAdapter(self.paths["refs/heads/a"], "stack-inspect", self.runner)
        plan = stack_publish.plan(self.intent, self.runner)
        self.assertTrue(plan["publication_ready"], plan)
        self.assertEqual(self.writes, [])
        pin = plan["plan"]["publication_plan_sha256"]
        result = stack_publish.publish(self.intent, self.runner, op_id="real-stack-fixture",
                                       plan_sha256=pin)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.writes, [("a", "github"), ("a", "gitlab"),
                                       ("b", "github"), ("b", "gitlab")])
        self.assertEqual(len(self.delivery_configs), 2)
        for side in self.heads:
            for branch, update in self.updates.items():
                self.assertEqual(self.heads[side][branch], update["new_sha"])
        again = stack_publish.publish(self.intent, self.runner, op_id="real-stack-fixture",
                                      plan_sha256=pin)
        self.assertTrue(again["cached"])
        self.assertEqual(len(self.writes), 4)

    def test_missing_or_invalid_route_in_later_layer_refuses_before_reads(self):
        original = self.configs["b"]
        for field, value, reason in (
                ("github_remote", None, "github_remote_required"),
                ("github_remote", "--bad", "github_remote_required"),
                ("delivery", None, "gitlab_owned_delivery_required"),
                ("delivery", {**original["delivery"], "dialect": "bad"}, "gitlab_owned_delivery_required"),
                ("delivery", {**original["delivery"], "receipt_dir": str(self.repo)}, "pair_receipt_path_unproven")):
            with self.subTest(field=field, value=value):
                changed = dict(original)
                if value is None:
                    changed.pop(field)
                else:
                    changed[field] = value
                self.write("b.json", changed)
                with self.assertRaises(TGitError) as error:
                    stack_publish.plan(self.intent, self.runner)
                self.assertEqual(error.exception.code, reason)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.writes, [])


if __name__ == "__main__":
    unittest.main()
