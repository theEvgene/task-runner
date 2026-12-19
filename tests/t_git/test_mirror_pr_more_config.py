"""Offline config and op-id binding drift tests for the real mirror-pr adapter.

Real configuration files, mappings, bridge routes and durable operation
journals are exercised through the production loader, adapter and orchestrator.
Only external provider commands and GitHub HTTP responses are doubled.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.errors import EXIT_CONFLICT, EXIT_INVALID, TGitError  # noqa: E402
from t_git.mirror_pr import run_mirror_pr  # noqa: E402
from t_git.mirror_pr_config import (  # noqa: E402
    build_adapter,
    load_config,
    resolve_route,
)
from t_git.mirror_pr_model import binding, digest  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

from test_mirror_pr_adapter_support import (  # noqa: E402
    GITLAB_HOST,
    GITHUB_REPO,
    MR_URL,
    PR_URL,
    AdapterFixture,
    FakeProviderRunner,
)

OTHER_MR_URL = "https://gitlab.example/group/app/-/merge_requests/99"
OTHER_PROJECT = "group/other"
OTHER_GITLAB_REMOTE = f"https://{GITLAB_HOST}/{OTHER_PROJECT}.git"
OP_ID = "mirror-config-drift-1"


class MirrorPrMoreConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self, name: str) -> tuple[AdapterFixture, Path]:
        root = self.root / name
        root.mkdir(parents=True)
        return AdapterFixture(root), root / "state"

    def seed_completed(self, fixture: AdapterFixture, adapter, state_dir: Path,
                       op_id: str = OP_ID):
        pr = adapter.read_pr()
        binding_value = binding(
            pr, mode="draft", squash=False, base_branch="master",
            adapter_binding=adapter.binding)
        store = StateStore(state_dir)
        store.upsert_operation(op_id, {
            "command": "mirror-pr",
            "status": "completed",
            "request_digest": digest(binding_value),
            "binding": binding_value,
            "result": {
                "schema": "t-git-mirror-pr/1",
                "command": "mirror-pr",
                "op_id": op_id,
                "ok": True,
                "exit_code": 0,
                "outcome": "mirrored",
                "cached": False,
                "resumed": False,
                "mr": {"url": MR_URL},
            },
        })
        return dict(adapter.binding), store.get_operation(op_id)

    def assert_no_provider_writes(self, runner: FakeProviderRunner) -> None:
        self.assertEqual(
            [name for name, _ in runner.gitlab_commands()], [], runner.trace)
        for parts in runner.trace:
            if parts and parts[0] == "git":
                self.assertNotIn("push", parts, runner.trace)

    def assert_reuse_conflict(self, fixture: AdapterFixture, adapter,
                              runner: FakeProviderRunner, state_dir: Path,
                              original_record, op_id: str = OP_ID):
        result, code = run_mirror_pr(
            adapter, op_id=op_id, state_dir=state_dir)
        self.assertEqual(code, EXIT_CONFLICT, result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["cached"])
        self.assertTrue(result["resumed"])
        self.assertEqual(result["error"]["code"],
                         "mirror-pr-operation-request-conflict")
        self.assert_no_provider_writes(runner)
        self.assertEqual(StateStore(state_dir).get_operation(op_id),
                         original_record)
        return result

    # -- real config binding ---------------------------------------------
    def test_real_config_binding_matches_files_route_and_explicit_mr_url(self):
        fixture, _ = self.case("binding")
        path = fixture.write_config(gitlab_mr_url=MR_URL + "/")
        config, binding_value = load_config(path, PR_URL)

        self.assertEqual(config["gitlab_mr_url"], MR_URL)
        self.assertEqual(config["_gitlab_host"], GITLAB_HOST)
        self.assertEqual(config["_gitlab_project"], "group/app")
        self.assertEqual(binding_value, {
            "config_sha256": fixture.sha256(path),
            "mapping_sha256": fixture.sha256(fixture.mapping_path),
            "bridge_config_sha256": fixture.sha256(fixture.bridge_path),
            "route_sha256": digest(resolve_route(config)["bridge_route"]),
            "github_pr": PR_URL,
            "gitlab_host": GITLAB_HOST,
            "gitlab_project": "group/app",
            "gitlab_remote": fixture.base_config()["gitlab_remote"],
            "repo": str(fixture.repo.resolve()),
            "base_branch": "master",
        })

        runner = FakeProviderRunner(fixture)
        adapter = build_adapter(path, PR_URL, runner)
        self.assertEqual(adapter.binding, binding_value)
        self.assertEqual(adapter._mr_url, MR_URL)
        self.assertEqual(runner.trace, [])

    def test_explicit_mr_url_outside_configured_gitlab_identity_is_refused(self):
        cases = (
            ("other-project",
             "https://gitlab.example/group/other/-/merge_requests/7"),
            ("other-host",
             "https://other.example/group/app/-/merge_requests/7"),
            ("malformed", "https://gitlab.example/group/app/-/merge_requests/zero"),
            ("empty", ""),
        )
        for name, url in cases:
            with self.subTest(name=name):
                fixture, _ = self.case(f"bad-mr-url-{name}")
                path = fixture.write_config(gitlab_mr_url=url)
                with self.assertRaises(TGitError) as caught:
                    load_config(path, PR_URL)
                self.assertEqual(caught.exception.code,
                                 "mirror-pr-config-invalid")
                self.assertEqual(caught.exception.exit_code, EXIT_INVALID)

    # -- adapter input drift during an operation -------------------------
    def test_adapter_input_drift_refuses_before_provider_calls(self):
        def add_mapping_entry(fixture: AdapterFixture) -> None:
            mapping = json.loads(fixture.mapping_path.read_text(encoding="utf-8"))
            mapping["mirrors"][f"{GITLAB_HOST}/group/other"] = "owner/other"
            fixture.mapping_path.write_text(
                json.dumps(mapping), encoding="utf-8")

        def change_project(fixture: AdapterFixture) -> None:
            fixture.mapping_path.write_text(json.dumps({
                "version": "mirror-mapping/1",
                "mirrors": {f"{GITLAB_HOST}/{OTHER_PROJECT}": GITHUB_REPO},
            }), encoding="utf-8")
            fixture.write_config(
                gitlab_remote=OTHER_GITLAB_REMOTE,
                gitlab_mr_url=f"https://{GITLAB_HOST}/{OTHER_PROJECT}"
                              "/-/merge_requests/7")

        def change_route(fixture: AdapterFixture) -> None:
            bridge = json.loads(fixture.bridge_path.read_text(encoding="utf-8"))
            bridge["targets"]["lenovo"]["wait_seconds"] = 0.05
            fixture.bridge_path.write_text(
                json.dumps(bridge), encoding="utf-8")

        def change_explicit_mr_url(fixture: AdapterFixture) -> None:
            fixture.write_config(gitlab_mr_url=OTHER_MR_URL)

        mutations = (
            ("mapping", add_mapping_entry),
            ("project", change_project),
            ("route", change_route),
            ("explicit-mr-url", change_explicit_mr_url),
        )
        for name, mutate in mutations:
            with self.subTest(name=name):
                fixture, _ = self.case(f"input-drift-{name}")
                runner = FakeProviderRunner(fixture)
                adapter = fixture.adapter(runner, gitlab_mr_url=MR_URL)
                mutate(fixture)
                with self.assertRaises(TGitError) as caught:
                    adapter.read_pr()
                self.assertEqual(caught.exception.code,
                                 "mirror-pr-input-changed")
                self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
                self.assertEqual(runner.trace, [])

    # -- op-id binding drift with real config ----------------------------
    def test_same_real_config_replays_cached_completed_operation(self):
        fixture, state_dir = self.case("same-config")
        runner = FakeProviderRunner(fixture)
        adapter = fixture.adapter(runner, gitlab_mr_url=MR_URL)
        original_binding, original_record = self.seed_completed(
            fixture, adapter, state_dir)

        replay_runner = FakeProviderRunner(fixture)
        replay_adapter = fixture.adapter(replay_runner, gitlab_mr_url=MR_URL)
        self.assertEqual(replay_adapter.binding, original_binding)
        result, code = run_mirror_pr(
            replay_adapter, op_id=OP_ID, state_dir=state_dir)
        self.assertEqual(code, 0, result)
        self.assertTrue(result["cached"])
        self.assertTrue(result["resumed"])
        self.assertEqual(result["mr"]["url"], MR_URL)
        self.assert_no_provider_writes(replay_runner)
        self.assertEqual(StateStore(state_dir).get_operation(OP_ID),
                         original_record)

    def test_op_id_binding_refuses_changed_mapping(self):
        fixture, state_dir = self.case("mapping-drift")
        adapter = fixture.adapter(FakeProviderRunner(fixture))
        original_binding, original_record = self.seed_completed(
            fixture, adapter, state_dir)

        mapping = json.loads(fixture.mapping_path.read_text(encoding="utf-8"))
        mapping["mirrors"][f"{GITLAB_HOST}/group/other"] = "owner/other"
        fixture.mapping_path.write_text(json.dumps(mapping), encoding="utf-8")

        runner = FakeProviderRunner(fixture)
        changed = fixture.adapter(runner)
        self.assertEqual(changed.binding["config_sha256"],
                         original_binding["config_sha256"])
        self.assertEqual(changed.binding["route_sha256"],
                         original_binding["route_sha256"])
        self.assertNotEqual(changed.binding["mapping_sha256"],
                            original_binding["mapping_sha256"])
        self.assert_reuse_conflict(
            fixture, changed, runner, state_dir, original_record)

    def test_op_id_binding_refuses_changed_project(self):
        fixture, state_dir = self.case("project-drift")
        adapter = fixture.adapter(FakeProviderRunner(fixture))
        original_binding, original_record = self.seed_completed(
            fixture, adapter, state_dir)

        fixture.mapping_path.write_text(json.dumps({
            "version": "mirror-mapping/1",
            "mirrors": {f"{GITLAB_HOST}/{OTHER_PROJECT}": GITHUB_REPO},
        }), encoding="utf-8")

        runner = FakeProviderRunner(fixture)
        changed = fixture.adapter(runner, gitlab_remote=OTHER_GITLAB_REMOTE)
        self.assertEqual(changed.binding["gitlab_project"], OTHER_PROJECT)
        self.assertNotEqual(changed.binding["gitlab_project"],
                            original_binding["gitlab_project"])
        self.assertNotEqual(changed.binding["gitlab_remote"],
                            original_binding["gitlab_remote"])
        self.assert_reuse_conflict(
            fixture, changed, runner, state_dir, original_record)

    def test_op_id_binding_refuses_changed_route(self):
        fixture, state_dir = self.case("route-drift")
        adapter = fixture.adapter(FakeProviderRunner(fixture))
        original_binding, original_record = self.seed_completed(
            fixture, adapter, state_dir)

        bridge = json.loads(fixture.bridge_path.read_text(encoding="utf-8"))
        bridge["targets"]["lenovo"]["wait_seconds"] = 0.05
        fixture.bridge_path.write_text(json.dumps(bridge), encoding="utf-8")

        runner = FakeProviderRunner(fixture)
        changed = fixture.adapter(runner)
        self.assertEqual(changed.binding["config_sha256"],
                         original_binding["config_sha256"])
        self.assertEqual(changed.binding["mapping_sha256"],
                         original_binding["mapping_sha256"])
        self.assertNotEqual(changed.binding["route_sha256"],
                            original_binding["route_sha256"])
        self.assertNotEqual(changed.binding["bridge_config_sha256"],
                            original_binding["bridge_config_sha256"])
        self.assert_reuse_conflict(
            fixture, changed, runner, state_dir, original_record)

    def test_op_id_binding_refuses_changed_explicit_mr_url(self):
        fixture, state_dir = self.case("explicit-mr-drift")
        adapter = fixture.adapter(FakeProviderRunner(fixture),
                                  gitlab_mr_url=MR_URL)
        original_binding, original_record = self.seed_completed(
            fixture, adapter, state_dir)

        runner = FakeProviderRunner(fixture)
        changed = fixture.adapter(runner, gitlab_mr_url=OTHER_MR_URL)
        self.assertNotEqual(changed.binding["config_sha256"],
                            original_binding["config_sha256"])
        self.assertEqual(changed.binding["mapping_sha256"],
                         original_binding["mapping_sha256"])
        self.assertEqual(changed.binding["route_sha256"],
                         original_binding["route_sha256"])
        self.assert_reuse_conflict(
            fixture, changed, runner, state_dir, original_record)


if __name__ == "__main__":
    unittest.main()
