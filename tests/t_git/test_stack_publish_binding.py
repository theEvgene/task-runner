"""Real publish()/OwnedStackPublisher binding path with provider IO faked."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "scripts"), str(HERE)]

from stack_publish_fixtures import Fixture
from t_git import pair_adapter, stack_publish
from t_git.errors import TGitError
from t_git.pair_contract import PairError
from t_gitlab.state import StateStore


class FakeProviderIO:
    """In-memory provider snapshots behind the real pair binding and journal."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.behaviors = {}
        self.observe_error = None
        self.pair = {"github": {"host": "github.example", "repo": "org/repo"},
                     "gitlab": {"host": "gitlab.example", "project": "team/repo"}}
        self.providers = {}
        self.parent = {}
        self.bindings = {}
        for index, node in enumerate(fixture.config["branches"]):
            name = node["ref"].split("/")[-1]
            parent = node["parent_ref"].split("/")[-1]
            self.parent[node["ref"]] = parent
            self.bindings[name] = {
                "source_branch": name, "target_branch": parent, "authorize": [],
                "mapping_sha256": "m" * 64, "bridge_config_sha256": "c" * 64,
                "route_sha256": "r" * 64,
                "github_pr": f"https://github.example/org/repo/pull/{index + 1}",
                "gitlab_mr": f"https://gitlab.example/team/repo/-/merge_requests/{index + 1}"}
            row = {"state": "open", "source_branch": name, "target_branch": parent,
                   "head_sha": node["head_sha"], "source_sha": node["head_sha"],
                   "target_sha": node["parent_sha"]}
            self.providers[node["ref"]] = {
                "github": {**row, "url": self.bindings[name]["github_pr"]},
                "gitlab": {**row, "url": self.bindings[name]["gitlab_mr"]}}

    def paths(self):
        pairs = {}
        for ref in self.providers:
            path = self.fixture.root / "pairs" / f"{ref.split('/')[-1]}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
            pairs[ref] = str(path)
        return {"schema": "t-git-stack-pairs/1", "pairs": pairs}

    def publish_rewrite(self, ref, action, mark_attempted):
        side = action["destination"]
        self.calls.append((ref, side))
        queue = self.behaviors.get((ref, side)) or []
        mode = queue.pop(0) if queue else "applied"
        if mode == "unknown":
            mark_attempted()
            return {"outcome": "unknown"}
        if mode == "delegated_refusal":
            # The real driver reserves the child, proves the submit never
            # started, releases that same reservation and raises its reason.
            mark_attempted()
            mark_attempted("not_started")
            raise PairError("fixture_dispatch_refused", 1)
        if mode == "driver_error":
            mark_attempted()
            raise TGitError("driver-no-result", "The driver ran without a result.",
                            exit_code=2)
        mark_attempted()
        row = self.providers[ref][side]
        row["head_sha"] = row["source_sha"] = action["desired_sha"]
        for child_ref, parent in self.parent.items():
            if parent == ref.split("/")[-1]:
                for child_side in stack_publish.SIDES:
                    self.providers[child_ref][child_side]["target_sha"] = action["desired_sha"]
        return {"outcome": "sent"}

    def adapter_class(self):
        io = self

        class FakePairAdapter:
            def __init__(self, path, command, runner):
                self.name = Path(path).stem
                self.ref = f"refs/heads/{self.name}"
                self.repo = Path(io.fixture.repo).resolve()
                self.binding = dict(io.bindings[self.name])
                self.pair = copy.deepcopy(io.pair)
                self.failures = 0

            def observe(self):
                if io.observe_error:
                    raise PairError(io.observe_error, 3)
                return copy.deepcopy(io.providers[self.ref])

            def publish_rewrite(self, action, before, child_id, mark_attempted):
                return io.publish_rewrite(self.ref, action, mark_attempted)

        return FakePairAdapter


class StackPublishBindingTests(unittest.TestCase):
    """The real publish()/OwnedStackPublisher bind path with provider IO faked."""

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.fixture = Fixture(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.io = FakeProviderIO(self.fixture)
        patcher = mock.patch.object(pair_adapter, "PairAdapter", self.io.adapter_class())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = self.root / "state" / self._testMethodName
        self.op_id = "stack-bind-1"
        self.runner = lambda argv: (1, "", "")
        self.intent = stack_publish.load_config({
            "schema": "t-git-stack-publish/1", "authorize": ["publish-rewrite"],
            "artifact_dir": str(self.fixture.root / "artifact"),
            "artifact_sha256": self.fixture.digest,
            "pair_config_file": str(self.root / "pairs.json"),
            "state_dir": str(self.state)})
        (self.root / "pairs.json").write_text(json.dumps(self.io.paths()), encoding="utf-8")
        # The reviewed digest is captured before any provider write; a resumed
        # attempt must reuse it instead of re-observing moved heads.
        self.plan_sha = stack_publish.plan(self.intent, self.runner)["plan"][
            "publication_plan_sha256"]

    def publish(self):
        return stack_publish.publish(self.intent, self.runner, op_id=self.op_id,
                                     plan_sha256=self.plan_sha, state_dir=str(self.state))

    def new_heads(self):
        return {update["ref"]: update["new_sha"]
                for update in self.fixture.manifest["updates"]}

    def test_partial_provider_success_then_same_op_resume(self):
        self.io.behaviors[("refs/heads/a", "gitlab")] = ["delegated_refusal"]
        first = self.publish()
        self.assertEqual((first["outcome"], first["exit_code"]), ("blocked", 1), first)
        self.assertEqual(self.io.calls, [("refs/heads/a", "github"),
                                        ("refs/heads/a", "gitlab")])
        second = self.publish()
        self.assertEqual(second["outcome"], "published", second)
        self.assertEqual(second["exit_code"], 0)
        self.assertEqual(self.io.calls.count(("refs/heads/a", "github")), 1)
        self.assertEqual(self.io.calls[2:], [("refs/heads/a", "gitlab"),
                                            ("refs/heads/b", "github"),
                                            ("refs/heads/b", "gitlab")])
        for ref, row in self.io.providers.items():
            for side, provider in row.items():
                self.assertEqual(provider["source_sha"], self.new_heads()[ref], (ref, side))

    def test_resume_refuses_an_unfamiliar_head(self):
        self.io.behaviors[("refs/heads/a", "gitlab")] = ["unknown"]
        self.publish()
        self.io.providers["refs/heads/a"]["github"].update(
            {"source_sha": "f" * 40, "head_sha": "f" * 40})
        sent = list(self.io.calls)
        with self.assertRaises(TGitError) as ctx:
            self.publish()
        self.assertEqual(ctx.exception.code, "stack_pair_resume_head_drift")
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertEqual(self.io.calls, sent)

    def test_delegated_refusal_releases_only_its_reservation(self):
        self.io.behaviors[("refs/heads/a", "gitlab")] = ["delegated_refusal"]
        first = self.publish()
        self.assertEqual((first["outcome"], first["exit_code"]), ("blocked", 1), first)
        self.assertEqual(first["error"]["code"], "fixture_dispatch_refused")
        record = StateStore(self.state).get_operation(self.op_id)
        child = record["layers"][0]["providers"]["gitlab"]
        self.assertEqual((child["status"], child["attempts"], child["refused"]),
                         ("pending", 0, 1))
        self.assertEqual(child["reason"], "fixture_dispatch_refused")
        second = self.publish()
        self.assertEqual(second["outcome"], "published", second)
        self.assertEqual(self.io.calls.count(("refs/heads/a", "github")), 1)

    def test_unknown_response_never_writes_again(self):
        self.io.behaviors[("refs/heads/a", "github")] = ["unknown"]
        first = self.publish()
        self.assertEqual(first["outcome"], "unknown", first)
        sent = list(self.io.calls)
        second = self.publish()
        self.assertEqual(second["outcome"], "unknown", second)
        self.assertEqual(second["error"]["code"], "stack_publish_unknown")
        self.assertEqual(self.io.calls, sent)

    def test_post_dispatch_driver_error_is_unknown_not_invalid_input(self):
        self.io.behaviors[("refs/heads/a", "github")] = ["driver_error"]
        first = self.publish()
        self.assertEqual((first["outcome"], first["exit_code"]), ("unknown", 3), first)
        self.assertEqual(first["error"]["code"], "stack_publish_unknown")
        sent = list(self.io.calls)
        second = self.publish()
        self.assertEqual(second["outcome"], "unknown", second)
        self.assertEqual(self.io.calls, sent)

    def test_provider_evidence_refusals_are_typed(self):
        self.io.observe_error = "stack_pair_evidence_unavailable"
        with self.assertRaises(TGitError) as ctx:
            stack_publish.plan(self.intent, self.runner)
        self.assertEqual(ctx.exception.code, "stack_pair_evidence_unavailable")
        self.assertEqual(ctx.exception.exit_code, 3)
        with self.assertRaises(TGitError) as ctx:
            self.publish()
        self.assertEqual(ctx.exception.code, "stack_pair_evidence_unavailable")
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertEqual(self.io.calls, [])


if __name__ == "__main__":
    unittest.main()
