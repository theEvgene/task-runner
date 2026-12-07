"""Named-route owner boundaries, including apply-commit's separate branch driver."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge_target_fixtures import TargetFixture, URL, bridge, parser_double
from t_gitlab import apply_commit, cli
from t_gitlab.bridge_runner import execute_via_bridge
from t_gitlab.bridge_stage import bridge_cfg_from_args
from t_gitlab.cli_exec import execute_local
from t_gitlab.models import TGitlabError


class RouteRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = TargetFixture(Path(temporary.name))

    def test_direct_transport_rejects_actual_cfg_drift_before_key_or_cached_result(self):
        f, op_id = self.fixture, "direct-cfg-drift"
        self.assertEqual(f.submit(op_id)[0], 3)
        f.complete(op_id)
        self.assertEqual(f.cli("resume", "--op-id", op_id)[0], 0)
        record = f.store.get_operation(op_id)
        cfg = bridge_cfg_from_args(argparse.Namespace(), operation=record)
        cfg["queue_dir"] = str(f.queues["primary"])
        before = f.store.path.read_bytes()
        with patch.object(bridge, "load_key", side_effect=AssertionError("drift must precede key read")):
            with self.assertRaises(TGitlabError) as error:
                execute_via_bridge(command=record["command"], params=record["params"], cfg=cfg,
                                   store=f.store, op_id=op_id)
        self.assertEqual(error.exception.code, "bridge_target_conflict")
        self.assertEqual(f.store.path.read_bytes(), before)
        self.assertEqual(len(f.job_files("secondary")), 1)
        self.assertEqual(len(f.job_files("primary")), 0)

    def test_legacy_operation_cannot_be_adopted_into_named_target(self):
        f, op_id = self.fixture, "legacy-adoption"
        with parser_double():
            code, result = f.cli(*f.approve_args(op_id), *f.explicit_args("primary"), "--wait", "0.04", "--poll", "0.005")
        self.assertEqual(code, 3, result)
        before, queue = f.store.path.read_bytes(), f.queue_bytes()
        for command in (["resume", "--op-id", op_id], ["status", "--op-id", op_id], f.approve_args(op_id)):
            with patch.object(bridge, "load_key", side_effect=AssertionError("unknown original route")):
                code, result = f.cli(*command, *f.named_args())
            self.assertEqual(code, 2, result)
            self.assertEqual(result["error"]["code"], "bridge_route_unbound")
            self.assertEqual(f.store.path.read_bytes(), before)
            self.assertEqual(f.queue_bytes(), queue)

    def test_local_owner_cannot_execute_an_existing_named_operation(self):
        f, op_id = self.fixture, "no-local-route"
        self.assertEqual(f.submit(op_id)[0], 3)
        record = f.store.get_operation(op_id)
        before = f.store.path.read_bytes()
        with self.assertRaises(TGitlabError) as error:
            execute_local(record["command"], record["params"], object(), argparse.Namespace(),
                          f.store, op_id, "lenovo-local")
        self.assertEqual(error.exception.code, "target_requires_bridge")
        self.assertEqual(f.store.path.read_bytes(), before)

    def test_malformed_route_refusal_preserves_unknown_record(self):
        f, op_id = self.fixture, "bad-route"
        self.assertEqual(f.submit(op_id)[0], 3)
        route = copy.deepcopy(f.store.get_operation(op_id)["bridge_route"])
        del route["key_format"]
        f.store.upsert_operation(op_id, {"bridge_route": route, "status": "in_progress"})
        before = f.store.path.read_bytes()
        with patch.object(bridge, "load_key", side_effect=AssertionError("bad route")):
            code, result = f.cli(*f.approve_args(op_id))
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "bridge_route_invalid")
        self.assertEqual(f.store.path.read_bytes(), before)

    def test_missing_route_marker_cannot_downgrade_routing_reservation_to_legacy(self):
        f, op_id = self.fixture, "missing-route"
        unavailable = TGitlabError("invalid_apply_commit", "Missing local revision", exit_code=2)
        with patch.object(apply_commit, "local_input", side_effect=unavailable):
            self.assertEqual(f.cli("apply-commit", "--url", URL, "--commit", "first",
                                   "--op-id", op_id, *f.named_args())[0], 2)
        record = f.store.get_operation(op_id)
        self.assertEqual(record["status"], "routing")
        self.assertNotIn("job_id", record)
        for marker in ("absent", None):
            corrupt = {key: value for key, value in record.items() if key != "bridge_route"}
            if marker is None:
                corrupt["bridge_route"] = None
            f.store.transition(op_id, lambda _old: corrupt)
            before, queues = f.store.path.read_bytes(), f.queue_bytes()
            for command in (["status", "--op-id", op_id], ["resume", "--op-id", op_id],
                            ["apply-commit", "--url", URL, "--commit", "first", "--op-id", op_id]):
                with patch.object(bridge, "load_key", side_effect=AssertionError("no legacy key")), \
                        patch.object(cli, "signed_source", side_effect=AssertionError("no legacy child")):
                    code, result = f.cli(*command, *f.explicit_args("primary"))
                self.assertEqual(code, 2, result)
                self.assertEqual(result["error"]["code"], "bridge_route_invalid")
                self.assertEqual(result["target"], "secondary")
                self.assertEqual(f.store.path.read_bytes(), before)
                self.assertEqual(f.queue_bytes(), queues)

    def test_apply_routing_reservation_cannot_change_initial_commit_after_local_failure(self):
        f, op_id = self.fixture, "apply-initial-request"
        first = {"repo": str(f.root), "url": URL, "inputCommit": "a" * 40}
        def unavailable(*_):
            raise TGitlabError("invalid_apply_commit", "Missing local revision", exit_code=2)
        with patch.object(apply_commit, "local_input", unavailable):
            code, result = f.cli("apply-commit", "--url", URL, "--commit", "first", "--op-id", op_id, *f.named_args())
        self.assertEqual(code, 2, result)
        record = f.store.get_operation(op_id)
        self.assertEqual(record["status"], "routing")
        self.assertNotIn("binding", record)
        before = f.store.path.read_bytes()
        with patch.object(apply_commit, "local_input", return_value=first), patch.object(
                cli, "signed_source", side_effect=AssertionError("changed request must not read source")):
            code, result = f.cli("apply-commit", "--url", URL, "--commit", "different", "--op-id", op_id)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["error"]["code"], "op_id_request_mismatch")
        self.assertEqual(f.store.path.read_bytes(), before)

    def test_apply_owner_rechecks_route_after_a_stale_legacy_preflight(self):
        f, op_id = self.fixture, "apply-route-race"
        def unavailable(*_):
            raise TGitlabError("invalid_apply_commit", "Missing local revision", exit_code=2)
        with patch.object(apply_commit, "local_input", unavailable):
            self.assertEqual(f.cli("apply-commit", "--url", URL, "--commit", "first", "--op-id", op_id, *f.named_args())[0], 2)
        before = f.store.path.read_bytes()
        # A caller observed no route before the named caller reserved it. Its
        # owner must check again under the real lock, before any source job.
        with patch.object(apply_commit, "local_input", return_value={"repo": str(f.root), "url": URL, "inputCommit": "a" * 40}):
            with self.assertRaises(TGitlabError) as error:
                apply_commit.prepare_once(f.store, op_id, f.root, URL, "first",
                                          lambda: self.fail("legacy source job after named binding"))
        self.assertEqual(error.exception.code, "bridge_route_invalid")
        self.assertEqual(f.store.path.read_bytes(), before)

    def test_apply_commit_pins_parent_before_source_reads_and_recovers_branch_job_on_original_route(self):
        f, op_id = self.fixture, "apply-target"
        repo = f.root / "repo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()
        git("init")
        git("config", "user.name", "Fixture")
        git("config", "user.email", "fixture@example.invalid")
        (repo / "file").write_text("base\n")
        git("add", ".")
        git("commit", "-m", "base")
        base = git("rev-parse", "HEAD")
        (repo / "file").write_text("changed\n")
        git("commit", "-am", "change")
        selected = git("rev-parse", "HEAD")
        # branch_push's existing path requires this share to be reachable from Dell.
        f.config["targets"]["secondary"]["shared_lenovo_dir"] = str(f.root / "shared-secondary")
        f.write_config()
        expected = copy.deepcopy(f.config["targets"]["secondary"])
        source = {"host": "gitlab.example", "project": "group/project", "source_branch": "topic", "head": base}
        observed_configs, driver_calls, source_routes = [], [], []
        original_job, final = "b" * 32, False
        real_run = subprocess.run

        def read_source(cfg, store, url):
            record = store.get_operation(op_id)
            self.assertEqual(record["bridge_target"], "secondary")
            self.assertEqual(record["bridge_route"]["queue_dir"], expected["queue_dir"])
            self.assertEqual(cfg["key_file"], expected["key_file"])
            source_routes.append(cfg["bridge_target"])
            return {**source, "head": record["preparedCommit"] if final else base, "ok": True}

        def branch_driver(argv, *args, **kwargs):
            if len(argv) < 2 or not str(argv[1]).endswith("branch_push.py"):
                return real_run(argv, *args, **kwargs)
            driver_calls.append(list(argv))
            settings = json.loads(Path(argv[argv.index("--config") + 1]).read_text())
            observed_configs.append(settings)
            receipt = {"jobId": original_job, "outcome": "published" if final else "unknown"}
            if final:
                receipt["sha"] = settings["commit"]
            return subprocess.CompletedProcess(argv, 0, json.dumps(receipt), "")

        with patch.object(cli.Path, "cwd", return_value=repo), patch.object(cli, "signed_source", read_source), \
                patch.object(apply_commit.subprocess, "run", branch_driver):
            code, pending = f.cli("apply-commit", "--url", URL, "--commit", selected, "--op-id", op_id, *f.named_args())
            self.assertEqual(code, 3, pending)
            self.assertEqual(pending["job_id"], original_job)
            self.assertEqual(pending["target"], "secondary")
            before = f.store.get_operation(op_id)
            f.config["targets"]["secondary"] = dict(f.config["targets"]["primary"])
            f.write_config()
            final = True
            # Resume uses apply_commit.signed_source; the fresh CLI closure is gone.
            with patch.object(apply_commit, "signed_source", read_source):
                code, ready = f.cli("resume", "--op-id", op_id)
            self.assertEqual(code, 0, ready)
            self.assertEqual(ready["target"], "secondary")
            self.assertEqual(ready["job_id"], original_job)
            self.assertEqual(ready["mr_url"], URL)
        self.assertEqual(len(driver_calls), 2)
        self.assertNotIn("--job-id", driver_calls[0])
        self.assertEqual(driver_calls[1][-3:], ["--job-id", original_job, "--reconcile"])
        for settings in observed_configs:
            self.assertEqual(settings["queue"], expected["queue_dir"])
            self.assertEqual(settings["key_file"], expected["key_file"])
            self.assertEqual(settings["key_format"], "base64")
        self.assertEqual(source_routes, ["secondary", "secondary"])
        self.assertEqual(f.store.get_operation(op_id)["bridge_route"], before["bridge_route"])
