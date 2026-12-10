"""Read-only stack pairing contracts, without a remote or a host mutation."""

import copy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_git.pair_contract import PairError
from t_git.stack_pair_plan import bind_stack, bind_stack_resume, publication_plan
from t_git.stack_publish_run import _layers


class StackPairPlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main, self.a, self.b, self.new_a, self.new_b = (str(i) * 40 for i in range(1, 6))
        self.stack = {"repo": str(self.root), "base": {"ref": "refs/heads/main", "sha": self.main},
                      "branches": [{"ref": "refs/heads/a", "parent_ref": "refs/heads/main",
                                    "head_sha": self.a, "parent_sha": self.main, "current_parent_sha": self.main},
                                   {"ref": "refs/heads/b", "parent_ref": "refs/heads/a",
                                    "head_sha": self.b, "parent_sha": self.a, "current_parent_sha": self.a}]}
        self.links = {"schema": "t-git-stack-pairs/1", "pairs": {
            node["ref"]: str(self.root / f"{i}.json") for i, node in enumerate(self.stack["branches"])}}
        self.calls = []
        self.adapters = {}
        for i, node in enumerate(self.stack["branches"]):
            binding = {"source_branch": node["ref"].split("/")[-1],
                       "target_branch": node["parent_ref"].split("/")[-1], "authorize": [],
                       "mapping_sha256": "m", "bridge_config_sha256": "c", "route_sha256": "r",
                       "github_pr": f"https://github.example/org/repo/pull/{i + 1}",
                       "gitlab_mr": f"https://gitlab.example/team/repo/-/merge_requests/{i + 1}"}
            snapshot = {side: {"url": binding[key], "state": "open", "source_branch": binding["source_branch"],
                               "target_branch": binding["target_branch"], "head_sha": node["head_sha"],
                               "source_sha": node["head_sha"], "target_sha": node["current_parent_sha"]}
                        for side, key in (("github", "github_pr"), ("gitlab", "gitlab_mr"))}

            def observe(snapshot=snapshot, ref=node["ref"]):
                self.calls.append(ref)
                return copy.deepcopy(snapshot)

            self.adapters[self.links["pairs"][node["ref"]]] = SimpleNamespace(
                repo=self.root, binding=binding, snapshot=snapshot, observe=observe,
                pair={"github": {"host": "github.example", "repo": "org/repo"},
                      "gitlab": {"host": "gitlab.example", "project": "team/repo"}})
        self.manifest = {"updates": [self.update(self.stack["branches"][0], self.main, self.new_a),
                                     self.update(self.stack["branches"][1], self.new_a, self.new_b)],
                         "unselected_descendants": []}

    def update(self, node, parent, new):
        return {"ref": node["ref"], "parent_ref": node["parent_ref"], "expected_old_sha": node["head_sha"],
                "old_base_sha": node["parent_sha"], "new_base_sha": parent, "new_sha": new,
                "tree_before": "a" * 40, "tree_after": "b" * 40, "changed": True}

    def bind(self):
        return bind_stack(self.stack, self.links, self.adapters.__getitem__)

    def test_exact_paired_dag_and_ordered_lease_plan(self):
        linked = self.bind()
        self.assertEqual(self.calls, ["refs/heads/a", "refs/heads/b"])
        plan = publication_plan(self.stack, self.manifest, linked, "a" * 64)
        self.assertEqual([step["expected_target_sha"] for step in plan["steps"]], [self.main, self.new_a])
        self.assertEqual(plan["steps"][1]["providers"]["gitlab"]["expected_old_sha"], self.b)
        self.assertEqual(plan["artifact_sha256"], "a" * 64)
        self.assertFalse(plan["publication_ready"])
        self.assertFalse(plan["published"])
        self.assertEqual(len(plan["publication_plan_sha256"]), 64)

    def test_binding_and_route_conflicts_refuse_before_provider_reads(self):
        adapter = list(self.adapters.values())[1]
        adapter.binding["target_branch"] = "wrong"
        with self.assertRaisesRegex(PairError, "stack_pair_binding_mismatch"):
            self.bind()
        adapter.binding["target_branch"] = "a"
        adapter.binding["route_sha256"] = "other"
        with self.assertRaisesRegex(PairError, "stack_pair_route_mismatch"):
            self.bind()
        self.assertEqual(self.calls, [])

    def test_missing_and_duplicate_config_refuse_without_reads(self):
        second = self.links["pairs"].pop("refs/heads/b")
        with self.assertRaisesRegex(PairError, "stack_pair_config_invalid"):
            self.bind()
        self.links["pairs"]["refs/heads/b"] = self.links["pairs"]["refs/heads/a"]
        with self.assertRaisesRegex(PairError, "stack_pair_config_duplicate"):
            self.bind()
        self.links["pairs"]["refs/heads/b"] = second
        self.assertEqual(self.calls, [])

    def test_remote_head_and_base_drift_are_not_local_stale_children(self):
        adapter = list(self.adapters.values())[1]
        for field in ("head_sha", "target_sha"):
            with self.subTest(field=field):
                old = adapter.snapshot["gitlab"][field]
                adapter.snapshot["gitlab"][field] = "f" * 40
                with self.assertRaisesRegex(PairError, "stack_pair_pin_mismatch") as ctx:
                    self.bind()
                self.assertEqual(ctx.exception.details["field"], field)
                adapter.snapshot["gitlab"][field] = old

    def test_artifact_order_and_stale_parent_refuse(self):
        linked = self.bind()
        reversed_manifest = {**self.manifest, "updates": list(reversed(self.manifest["updates"]))}
        with self.assertRaisesRegex(PairError, "stack_artifact_dependency_order"):
            publication_plan(self.stack, reversed_manifest, linked, "a" * 64)
        self.manifest["updates"][1]["new_base_sha"] = self.a
        with self.assertRaisesRegex(PairError, "stack_artifact_parent_mismatch"):
            publication_plan(self.stack, self.manifest, linked, "a" * 64)

    def resume(self):
        linked = self.bind()
        plan = publication_plan(self.stack, self.manifest, linked, "a" * 64)
        return plan, _layers(plan, "op-resume")

    def resume_bind(self, plan, layers):
        return bind_stack_resume(self.stack, self.links, self.adapters.__getitem__, plan, layers)

    def test_resume_allows_a_new_head_only_where_the_journal_progressed(self):
        plan, layers = self.resume()
        adapter = self.adapters[self.links["pairs"]["refs/heads/a"]]
        desired = plan["steps"][0]["new_sha"]
        adapter.snapshot["github"].update({"source_sha": desired, "head_sha": desired})
        # A pending child still requires the exact pre-publication old head.
        with self.assertRaisesRegex(PairError, "stack_pair_resume_head_drift") as ctx:
            self.resume_bind(plan, layers)
        self.assertEqual(ctx.exception.details["progressed"], False)
        layers[0]["providers"]["github"].update(status="applied", attempts=1)
        resumed = self.resume_bind(plan, layers)
        self.assertEqual(resumed["pairs"][0]["snapshot"]["github"]["source_sha"], desired)
        self.assertTrue(resumed["read_only"])
        self.assertEqual(len(resumed["pair_evidence_sha256"]), 64)

    def test_resume_keeps_identity_route_and_target_guards(self):
        plan, layers = self.resume()
        layers[0]["providers"]["github"].update(status="applied", attempts=1)
        adapter = self.adapters[self.links["pairs"]["refs/heads/a"]]
        adapter.snapshot["github"].update({"source_sha": plan["steps"][0]["new_sha"],
                                           "head_sha": plan["steps"][0]["new_sha"]})
        adapter.snapshot["github"]["target_sha"] = "e" * 40
        with self.assertRaisesRegex(PairError, "stack_pair_resume_target_drift"):
            self.resume_bind(plan, layers)
        adapter.snapshot["github"]["target_sha"] = self.main
        adapter.snapshot["github"]["url"] = "https://github.example/org/repo/pull/99"
        with self.assertRaisesRegex(PairError, "stack_pair_pin_mismatch") as ctx:
            self.resume_bind(plan, layers)
        self.assertEqual(ctx.exception.details["field"], "url")
        adapter.snapshot["github"]["url"] = plan["steps"][0]["providers"]["github"]["url"]
        adapter.snapshot["github"]["state"] = "merged"
        with self.assertRaisesRegex(PairError, "stack_pair_resume_not_open"):
            self.resume_bind(plan, layers)

    def test_resume_rejects_a_journal_that_disagrees_with_the_plan(self):
        plan, layers = self.resume()
        layers[0]["providers"]["github"]["desired_sha"] = "d" * 40
        with self.assertRaisesRegex(PairError, "stack_pair_resume_plan_mismatch"):
            self.resume_bind(plan, layers)
        layers[0]["providers"]["github"]["desired_sha"] = plan["steps"][0]["new_sha"]
        with self.assertRaisesRegex(PairError, "stack_pair_resume_plan_mismatch"):
            self.resume_bind(plan, list(reversed(layers)))
        with self.assertRaisesRegex(PairError, "stack_pair_resume_plan_mismatch"):
            self.resume_bind(plan, layers[:1])
        self.assertEqual(self.calls[-1], "refs/heads/b")
        self.assertIsNotNone(self.resume_bind(plan, layers))


if __name__ == "__main__":
    unittest.main()
