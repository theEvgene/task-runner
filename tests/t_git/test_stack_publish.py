"""Durable, lease-bound publication of a verified stack rewrite artifact."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import pair_adapter, stack, stack_publish
from t_git.errors import TGitError
from t_git.pair_contract import PairError, digest
from t_git.stack_pair_plan import publication_plan
from t_gitlab.state import StateStore


class Fixture:
    """One real source repo plus a real verified preparation artifact."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "source"
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                         "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                         "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"})
        self.git("init", "--quiet", "-b", "main")
        self.main = self.commit("base", "base")
        self.git("checkout", "--quiet", "-b", "a")
        self.a1 = self.commit("a1", "a1")
        self.a_tip = self.commit("a2", "a2")
        self.git("checkout", "--quiet", "-b", "b")
        self.b_tip = self.commit("b1", "b1")
        self.config = {
            "schema": "t-git-stack-config/1", "repo": str(self.repo),
            "base": {"ref": "refs/heads/main", "sha": self.main},
            "branches": [
                {"ref": "refs/heads/a", "head_sha": self.a_tip,
                 "parent_ref": "refs/heads/main", "parent_sha": self.main},
                {"ref": "refs/heads/b", "head_sha": self.b_tip,
                 "parent_ref": "refs/heads/a", "parent_sha": self.a_tip},
            ],
            "rewrite": {"kind": "squash", "ref": "refs/heads/a",
                        "commits": [self.a1, self.a_tip], "parent_sha": self.main,
                        "message": "Squash the first layer",
                        "descendants": ["refs/heads/b"]},
        }
        prepared = stack.prepare(self.config, root / "artifact")
        self.manifest = prepared["artifact"]
        self.digest = prepared["artifact_sha256"]
        self.plan_source = {"repo": self.manifest["source_repo"], "base": self.manifest["base"],
                            "branches": stack.inspect(self.config)["branches"]}
    def git(self, *args):
        proc = subprocess.run(
            ["git", "-c", "commit.gpgSign=false", "-c", f"core.hooksPath={os.devnull}",
             "-C", str(self.repo), *args],
            env=self.env, capture_output=True, check=True, text=True, encoding="utf-8")
        return proc.stdout.strip()

    def commit(self, name, content):
        (self.repo / name).write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        self.git("commit", "--quiet", "-m", name)
        return self.git("rev-parse", "HEAD")

    def linked(self, leases):
        pairs = []
        for ref, (old, target) in leases.items():
            node = next(item for item in self.plan_source["branches"] if item["ref"] == ref)
            row = {"state": "open", "source_branch": ref.split("/")[-1],
                   "target_branch": node["parent_ref"].split("/")[-1],
                   "head_sha": node["head_sha"], "source_sha": old, "target_sha": target,
                   "url": f"https://example.invalid/{ref}"}
            pairs.append({"ref": ref, "parent_ref": node["parent_ref"],
                          "snapshot": {"github": dict(row), "gitlab": dict(row)}})
        evidence = {"base": self.plan_source["base"], "pairs": pairs}
        return {**evidence, "pair_evidence_sha256": digest(evidence)}

    def plan(self, leases=None):
        leases = leases or {"refs/heads/a": (self.a_tip, self.main),
                            "refs/heads/b": (self.b_tip, self.a_tip)}
        info = stack.inspect(self.config)
        return publication_plan(info, self.manifest, self.linked(leases), self.digest)


class FakeOwner:
    """Provider-shaped state with injectable publication failures."""

    def __init__(self, plan, *, failures=(), unknowns=(), not_started=(), initial=None,
                 refusals=None, driver_errors=()):
        self.steps = plan["steps"]
        self.failures = set(failures)
        self.unknowns = set(unknowns)
        self.not_started = set(not_started)
        self.driver_errors = set(driver_errors)
        # Counted proven pre-submit refusals, like the real driver proof.
        self.refusals = dict(refusals or {})
        self.publishes = []
        self.providers = {}
        for step in self.steps:
            leases = (initial or {}).get(step["ref"])
            self.providers[step["ref"]] = {
                side: {"state": "open",
                       "source_sha": (leases[0] if leases else
                                      step["providers"][side]["expected_old_sha"]),
                       "target_sha": leases[1] if leases else step["expected_target_sha"]}
                for side in stack_publish.SIDES}

    def observe(self, ref):
        return {side: dict(row) for side, row in self.providers[ref].items()}

    def publish(self, ref, side, step, snapshot, child_id, mark_attempted, intent, plan_sha):
        self.publishes.append((ref, side, child_id))
        if (ref, side) in self.not_started:
            # Definitive pre-dispatch refusal: nothing reached the provider.
            mark_attempted("not_started")
            raise stack_publish.PairError("fixture_dispatch_refused", 1)
        if self.refusals.get((ref, side), 0):
            # The real driver reserves the child, learns the submit never
            # started, releases that same reservation and raises the reason.
            self.refusals[(ref, side)] -= 1
            mark_attempted()
            mark_attempted("not_started")
            raise stack_publish.PairError("fixture_dispatch_refused", 1)
        if (ref, side) in self.driver_errors:
            mark_attempted()
            raise TGitError("driver-no-result", "The driver ran without a result.",
                            exit_code=2)
        if (ref, side) in self.failures:
            mark_attempted()
            raise stack_publish.PairError("fixture_publication_lost", 3)
        mark_attempted()
        if (ref, side) in self.unknowns:
            return {"outcome": "unknown", "reason": "fixture_publication_unconfirmed"}
        self.providers[ref][side]["source_sha"] = step["new_sha"]
        for child in self.steps:
            if child["parent_ref"] == ref:
                for child_side in stack_publish.SIDES:
                    self.providers[child["ref"]][child_side]["target_sha"] = step["new_sha"]
        return {"outcome": "sent"}


class StackPublishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.fixture = Fixture(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def setUp(self):
        self.plan = self.fixture.plan()
        self.intent = {"artifact_sha256": self.fixture.digest,
                       "authorize": ["publish-rewrite"]}
        self.store = StateStore(self.root / "state" / self._testMethodName)
        self.op_id = "stack-eval-1"

    def execute(self, plan=None, owner=None):
        plan = plan or self.plan
        owner = owner or FakeOwner(plan)
        result = stack_publish.execute_plan(self.intent, self.fixture.manifest, plan,
                                            owner, self.store, self.op_id)
        return result, owner

    def test_both_layers_publish_in_dag_and_provider_order(self):
        result, owner = self.execute()
        self.assertEqual(result["outcome"], "published", result)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["mutation_sequence"], [
            "refs/heads/a:github", "refs/heads/a:gitlab",
            "refs/heads/b:github", "refs/heads/b:gitlab"])
        self.assertEqual([item[:2] for item in owner.publishes], [
            ("refs/heads/a", "github"), ("refs/heads/a", "gitlab"),
            ("refs/heads/b", "github"), ("refs/heads/b", "gitlab")])
        new = {step["ref"]: step["new_sha"] for step in self.plan["steps"]}
        for ref, row in owner.providers.items():
            for side, provider in row.items():
                self.assertEqual(provider["source_sha"], new[ref], (ref, side))
        record = self.store.get_operation(self.op_id)
        self.assertEqual(record["status"], "published")
        self.assertEqual(record["plan"]["publication_plan_sha256"],
                         self.plan["publication_plan_sha256"])

    def test_partial_success_after_first_provider_resumes_without_repeat(self):
        owner = FakeOwner(self.plan, not_started={("refs/heads/a", "gitlab")})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["outcome"], "blocked", first)
        self.assertEqual(first["exit_code"], 1)
        self.assertEqual(owner.providers["refs/heads/a"]["github"]["source_sha"],
                         self.plan["steps"][0]["new_sha"])
        self.assertEqual(owner.providers["refs/heads/a"]["gitlab"]["source_sha"],
                         self.fixture.a_tip)
        record = self.store.get_operation(self.op_id)
        self.assertEqual(record["layers"][0]["providers"]["github"]["status"], "applied")
        self.assertEqual(record["layers"][0]["providers"]["gitlab"]["status"], "pending")
        self.assertEqual(record["layers"][0]["providers"]["gitlab"]["attempts"], 0)

        owner.not_started.clear()
        sent_before = len(owner.publishes)
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["outcome"], "published", second)
        resumed = [item[:2] for item in owner.publishes[sent_before:]]
        self.assertNotIn(("refs/heads/a", "github"), resumed)
        self.assertEqual(resumed, [("refs/heads/a", "gitlab"),
                                   ("refs/heads/b", "github"),
                                   ("refs/heads/b", "gitlab")])

    def test_exception_after_dispatch_is_unknown_and_never_repeated(self):
        owner = FakeOwner(self.plan, failures={("refs/heads/a", "github")})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["outcome"], "unknown", first)
        self.assertEqual(first["exit_code"], 3)
        sent = list(owner.publishes)
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["outcome"], "unknown", second)
        self.assertEqual(owner.publishes, sent)

    def test_unconfirmed_response_is_unknown_and_never_repeated(self):
        owner = FakeOwner(self.plan, unknowns={("refs/heads/a", "github")})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["outcome"], "unknown", first)
        self.assertEqual(first["exit_code"], 3)
        self.assertIn("stack_publish_unknown", first["error"]["code"])
        sent = list(owner.publishes)
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["outcome"], "unknown", second)
        self.assertEqual(second["error"]["code"], "stack_publish_unknown")
        self.assertEqual(owner.publishes, sent)

    def test_proven_delegated_refusal_releases_only_its_child_and_stays_typed(self):
        owner = FakeOwner(self.plan, refusals={("refs/heads/a", "gitlab"): 1})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["outcome"], "blocked", first)
        self.assertEqual(first["exit_code"], 1)
        self.assertEqual(first["error"]["code"], "fixture_dispatch_refused")
        self.assertEqual(owner.providers["refs/heads/a"]["github"]["source_sha"],
                         self.plan["steps"][0]["new_sha"])
        self.assertEqual(owner.providers["refs/heads/a"]["gitlab"]["source_sha"],
                         self.fixture.a_tip)
        record = self.store.get_operation(self.op_id)
        gitlab = record["layers"][0]["providers"]["gitlab"]
        self.assertEqual((gitlab["status"], gitlab["attempts"], gitlab["refused"]),
                         ("pending", 0, 1))
        self.assertEqual(gitlab["reason"], "fixture_dispatch_refused")
        self.assertEqual(record["layers"][0]["providers"]["github"]["status"], "applied")

        sent_before = len(owner.publishes)
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["outcome"], "published", second)
        self.assertEqual([item[:2] for item in owner.publishes[sent_before:]],
                         [("refs/heads/a", "gitlab"), ("refs/heads/b", "github"),
                          ("refs/heads/b", "gitlab")])

    def test_repeated_proven_refusals_bound_the_same_operation(self):
        owner = FakeOwner(self.plan, refusals={("refs/heads/a", "github"): 5})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["error"]["code"], "fixture_dispatch_refused")
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["error"]["code"], "fixture_dispatch_refused")
        self.assertEqual(self.store.get_operation(self.op_id)["layers"][0]
                         ["providers"]["github"]["refused"], 2)
        sent = list(owner.publishes)
        third, _ = self.execute(owner=owner)
        self.assertEqual(third["outcome"], "blocked", third)
        self.assertEqual(third["exit_code"], 1)
        self.assertEqual(third["error"]["code"], "stack_publish_refused_repeated")
        self.assertEqual(third["error"]["details"]["reason"], "fixture_dispatch_refused")
        self.assertEqual(third["error"]["details"]["refusals"], 2)
        self.assertEqual(owner.publishes, sent)

    def test_driver_error_after_dispatch_is_unknown_with_readback(self):
        owner = FakeOwner(self.plan, driver_errors={("refs/heads/a", "github")})
        first, _ = self.execute(owner=owner)
        self.assertEqual(first["outcome"], "unknown", first)
        self.assertEqual(first["exit_code"], 3)
        self.assertEqual(first["error"]["code"], "stack_publish_unknown")
        child = self.store.get_operation(self.op_id)["layers"][0]["providers"]["github"]
        self.assertEqual((child["status"], child["attempts"]), ("unknown", 1))
        sent = list(owner.publishes)
        second, _ = self.execute(owner=owner)
        self.assertEqual(second["outcome"], "unknown", second)
        self.assertEqual(owner.publishes, sent)

    def test_stale_child_lease_refuses_before_any_write(self):
        plan = self.fixture.plan({"refs/heads/a": ("9" * 40, self.fixture.main),
                                  "refs/heads/b": (self.fixture.b_tip, self.fixture.a_tip)})
        owner = FakeOwner(plan, initial={"refs/heads/a": ("7" * 40, self.fixture.main),
                                         "refs/heads/b": (self.fixture.b_tip, self.fixture.a_tip)})
        result, _ = self.execute(plan=plan, owner=owner)
        self.assertEqual(result["exit_code"], 4, result)
        self.assertEqual(result["error"]["code"], "stack_publish_stale_child")
        self.assertEqual(owner.publishes, [])
        self.assertEqual(result["error"]["details"]["expected_sha"], "9" * 40)

    def test_stale_target_lease_refuses_before_any_write(self):
        plan = self.fixture.plan({"refs/heads/a": (self.fixture.a_tip, "8" * 40),
                                  "refs/heads/b": (self.fixture.b_tip, self.fixture.a_tip)})
        owner = FakeOwner(plan, initial={"refs/heads/a": (self.fixture.a_tip, "6" * 40),
                                         "refs/heads/b": (self.fixture.b_tip, self.fixture.a_tip)})
        result, _ = self.execute(plan=plan, owner=owner)
        self.assertEqual(result["exit_code"], 4, result)
        self.assertEqual(result["error"]["code"], "stack_publish_stale_target")
        self.assertEqual(owner.publishes, [])

    def test_tampered_artifact_parent_or_tree_refuses(self):
        plan = copy.deepcopy(self.plan)
        plan["steps"][0]["tree_after"] = "b" * 40
        owner = FakeOwner(plan)
        result, _ = self.execute(plan=plan, owner=owner)
        self.assertEqual(result["exit_code"], 4, result)
        self.assertEqual(result["error"]["code"], "stack_artifact_parent_mismatch")
        self.assertEqual(owner.publishes, [])

    def test_same_operation_replay_is_a_cached_receipt(self):
        first, owner = self.execute()
        self.assertEqual(first["outcome"], "published")
        sent = list(owner.publishes)
        replay, _ = self.execute(owner=owner)
        self.assertTrue(replay.get("cached"))
        self.assertEqual(owner.publishes, sent)

    def test_truncated_layer_journal_is_a_typed_conflict(self):
        _, owner = self.execute()
        sent = list(owner.publishes)
        self.store.upsert_operation(self.op_id, {"status": "planned", "layers": []})
        with self.assertRaises(TGitError) as ctx:
            self.execute(owner=owner)
        self.assertEqual(ctx.exception.code, "stack_publish_journal_mismatch")
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertEqual(owner.publishes, sent)

    def test_reordered_layer_journal_is_a_typed_conflict(self):
        _, owner = self.execute()
        layers = copy.deepcopy(self.store.get_operation(self.op_id)["layers"])
        layers.reverse()
        self.store.upsert_operation(self.op_id, {"status": "planned", "layers": layers})
        with self.assertRaises(TGitError) as ctx:
            self.execute(owner=owner)
        self.assertEqual(ctx.exception.code, "stack_publish_journal_mismatch")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_layer_journal_without_provider_rows_is_a_typed_conflict(self):
        _, owner = self.execute()
        layers = copy.deepcopy(self.store.get_operation(self.op_id)["layers"])
        layers[0]["providers"] = {}
        self.store.upsert_operation(self.op_id, {"status": "planned", "layers": layers})
        with self.assertRaises(TGitError) as ctx:
            self.execute(owner=owner)
        self.assertEqual(ctx.exception.code, "stack_publish_journal_mismatch")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_publish_requires_exact_authorization_digest_and_op_id(self):
        intent = dict(self.intent)
        with self.assertRaises(TGitError) as ctx:
            stack_publish.publish({**intent, "authorize": []}, lambda argv: (1, "", ""),
                                  op_id=self.op_id, plan_sha256="a" * 64)
        self.assertEqual(ctx.exception.code, "stack_publish_authorization_required")
        with self.assertRaises(TGitError) as ctx:
            stack_publish.publish(intent, lambda argv: (1, "", ""),
                                  op_id=self.op_id, plan_sha256=None)
        self.assertEqual(ctx.exception.code, "stack_publish_plan_digest_required")

    def test_config_requires_absolute_paths_and_explicit_intent(self):
        base = {"schema": "t-git-stack-publish/1", "artifact_dir": str(self.root / "artifact"),
                "artifact_sha256": self.fixture.digest,
                "pair_config_file": str(self.root / "pairs.json")}
        self.assertEqual(stack_publish.load_config(base)["authorize"], [])
        with self.assertRaises(TGitError) as ctx:
            stack_publish.load_config({**base, "authorize": ["push"]})
        self.assertEqual(ctx.exception.code, "stack_publish_authorization_invalid")
        with self.assertRaises(TGitError) as ctx:
            stack_publish.load_config({**base, "artifact_dir": "artifact"})
        self.assertEqual(ctx.exception.code, "stack_publish_config_invalid")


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
