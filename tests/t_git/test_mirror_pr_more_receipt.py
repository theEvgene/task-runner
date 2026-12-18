"""Offline signed first-import receipt and cleanup tests for mirror-pr."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.errors import EXIT_BLOCKED, EXIT_UNKNOWN, TGitError
from t_git.mirror_pr_config import resolve_route
from t_git.mirror_pr_source import PINS, signed_import_branch, trust_pins

from test_mirror_pr_adapter_support import AdapterFixture

BRANCH = "feature/topic"
TIP = "a" * 40
JOB_ID = "0123456789abcdef0123456789abcdef"
TOKEN = "fedcba9876543210"


def _arg(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class SignedRouteRunner:
    """Offline double for the three signed-route subprocess boundaries."""

    def __init__(self, fixture: AdapterFixture) -> None:
        self.fixture = fixture
        self.calls: list[list[str]] = []
        self.workspaces: list[Path] = []
        self.import_argv: list[str] | None = None
        self.env_during_import: dict[str, str] | None = None
        self.job_id = JOB_ID
        self.import_code = 0
        self.receipt_mode = "file"
        self.receipt_mutator = None
        self.fetch_response: tuple[int, str, str] | None = None
        self.request_response: tuple[int, str, str] | None = None
        self.submit_response: tuple[int, str, str] | None = None
        self.request: dict | None = None

    @staticmethod
    def fetch_result(exported, *, code: int = 0, err: str = "",
                     **fields) -> tuple[int, str, str]:
        payload = {
            "kind": "result", "id": JOB_ID, "status": "error",
            "exit_code": 1, "timed_out": False, "output_truncated": False,
            "stdout": exported if isinstance(exported, str) else json.dumps(exported),
            "stderr": "first export refused",
        }
        payload.update(fields)
        return code, json.dumps(payload), err

    def __call__(self, argv) -> tuple[int, str, str]:
        parts = [str(part) for part in argv]
        self.calls.append(parts)
        name = Path(parts[1]).name
        if name == "dell_request.py":
            return self._request(parts)
        if name == "lan_bridge.py" and parts[2] == "submit":
            return self._submit(parts)
        if name == "lan_bridge.py" and parts[2] == "fetch":
            return self._fetch(parts)
        if name == "dell_first_import.py":
            return self._import(parts)
        raise AssertionError(f"unexpected command: {parts}")

    def _request(self, parts: list[str]) -> tuple[int, str, str]:
        if self.request_response is not None:
            return self.request_response
        shared = Path(_arg(parts, "--shared"))
        token = _arg(parts, "--token")
        request_name = _arg(parts, "--request-name")
        request_path = shared / request_name
        command_file = Path(_arg(parts, "--command-file"))
        request = {
            "schema": "dell-lan-first-request/1",
            "token": token,
            "shared": str(shared),
            "remoteUrl": _arg(parts, "--remote-url"),
            "refFull": _arg(parts, "--ref-full"),
            "bundleName": f"dell-first-{token}.bundle",
            "manifestName": f"dell-first-{token}.manifest.json",
        }
        self.request = request
        text = json.dumps(request, separators=(",", ":")) + "\n"
        request_path.write_bytes(text.encode("utf-8"))
        command_file.write_text("fixture\n", encoding="utf-8")
        facts = {
            "schema": "dell-lan-request/1",
            "kind": "dell-lan-first-request/1",
            "requestPath": str(request_path),
            "requestSha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "commandFile": str(command_file),
            "returnFile": str(shared / f"dell-first-{token}.manifest.json"),
        }
        return 0, json.dumps(facts) + "\n", ""

    def _submit(self, parts: list[str]) -> tuple[int, str, str]:
        if self.submit_response is not None:
            return self.submit_response
        return 0, f"JOBID={self.job_id}\n", ""

    def _import(self, parts: list[str]) -> tuple[int, str, str]:
        self.import_argv = parts
        self.env_during_import = {
            key: value for key, value in os.environ.items()
            if key.startswith("GIT_CONFIG_")
        }
        receipt_path = Path(_arg(parts, "--receipt"))
        repo_out = Path(_arg(parts, "--repo-out"))
        workspace = repo_out.parent
        self.workspaces.append(workspace)
        repo_out.mkdir(parents=True, exist_ok=True)
        (repo_out / "imported.txt").write_text("imported\n", encoding="utf-8")
        (workspace / "scratch.tmp").write_text("scratch\n", encoding="utf-8")
        receipt = {
            "schema": "dell-first-import/1",
            "verdict": "imported",
            "reason": "imported",
            "jobId": _arg(parts, "--job-id"),
            "remoteUrl": _arg(parts, "--remote-url"),
            "refFull": f"refs/heads/{_arg(parts, '--branch')}",
            "baseSha": TIP,
            "repo": {"path": str(repo_out), "created": True, "head": TIP},
            "origin": {"project": _arg(parts, "--expected-project"),
                       "projectMatches": True},
            "driver": {"freshness": "verified-pinned"},
            "dellDriver": {"freshness": "verified-pinned"},
            "bridge": {"freshness": "verified-pinned"},
            "bundle": {"verified": True},
            "manifest": {"match": True},
        }
        if self.receipt_mutator is not None:
            self.receipt_mutator(receipt)
        stdout = ""
        if self.receipt_mode == "file":
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        elif self.receipt_mode == "stdout":
            stdout = json.dumps({"ignored": True}) + "\n" + json.dumps(receipt) + "\n"
        elif self.receipt_mode == "malformed":
            receipt_path.write_text("{not-json", encoding="utf-8")
        elif self.receipt_mode == "none":
            pass
        else:
            raise AssertionError(f"unknown receipt mode: {self.receipt_mode}")
        return self.import_code, stdout, ""

    def _fetch(self, parts: list[str]) -> tuple[int, str, str]:
        if self.fetch_response is not None:
            return self.fetch_response
        request = self.request or {}
        exported = {
            "schema": "dell-lan-first-export/1",
            "outcome": "refused",
            "reason": "ref-absent",
            "detail": "ls-remote reported no ref",
            "refFull": request.get("refFull"),
            "remoteUrl": request.get("remoteUrl"),
        }
        return self.fetch_result(exported)


class MirrorPrMoreReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.fixture = AdapterFixture(Path(self.temp.name))
        self.config, _ = self.fixture.load()
        self.route = resolve_route(self.config)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def open_branch(self, runner: SignedRouteRunner, branch: str = BRANCH):
        return signed_import_branch(
            runner, config=self.config, route=self.route, repo=self.fixture.repo,
            host=self.config["_gitlab_host"],
            project=self.config["_gitlab_project"],
            remote=self.config["gitlab_remote"], branch=branch)

    def assert_cleaned(self, runner: SignedRouteRunner) -> None:
        self.assertTrue(runner.workspaces)
        for workspace in runner.workspaces:
            self.assertFalse(workspace.exists(), workspace)

    def expect_error(self, runner: SignedRouteRunner, code: str, exit_code: int,
                     branch: str = BRANCH, *,
                     cleaned: bool = True) -> TGitError:
        with self.assertRaises(TGitError) as caught:
            with self.open_branch(runner, branch) as imported:
                self.fail(f"expected failure, got {imported!r}")
        error = caught.exception
        self.assertEqual(error.code, code, error.to_dict())
        self.assertEqual(error.exit_code, exit_code, error.to_dict())
        if cleaned:
            self.assert_cleaned(runner)
        return error

    def test_valid_receipt_imports_branch_and_restores_environment(self):
        before = {k: v for k, v in os.environ.items()
                  if k.startswith("GIT_CONFIG_")}
        runner = SignedRouteRunner(self.fixture)
        with self.open_branch(runner) as imported:
            self.assertIsNotNone(imported)
            self.assertEqual(imported.branch, BRANCH)
            self.assertEqual(imported.tip, TIP)
            self.assertEqual(imported.job_id, JOB_ID)
            self.assertEqual(imported.repo, runner.workspaces[0] / "source-repo")
            self.assertEqual(imported.receipt["schema"], "dell-first-import/1")
            self.assertTrue((imported.repo / "imported.txt").is_file())
            during = runner.env_during_import or {}
            count = int(during.get("GIT_CONFIG_COUNT", "0"))
            values = [during.get(f"GIT_CONFIG_VALUE_{index}")
                      for index in range(count)]
            self.assertIn("mirror-pr-transient", values)
        self.assert_cleaned(runner)
        after = {k: v for k, v in os.environ.items()
                 if k.startswith("GIT_CONFIG_")}
        self.assertEqual(after, before)
        assert runner.import_argv is not None
        for pin in PINS:
            flag = "--" + pin.replace("_", "-")
            self.assertEqual(_arg(runner.import_argv, flag),
                             trust_pins(self.config)[pin])
        self.assertEqual([Path(call[1]).name for call in runner.calls],
                         ["dell_request.py", "lan_bridge.py",
                          "dell_first_import.py"])

    def test_missing_receipt_file_accepts_stdout_json(self):
        runner = SignedRouteRunner(self.fixture)
        runner.receipt_mode = "stdout"
        with self.open_branch(runner) as imported:
            self.assertIsNotNone(imported)
            self.assertEqual(imported.tip, TIP)
        self.assert_cleaned(runner)

    def test_malformed_or_wrong_schema_receipt_refused_and_cleaned(self):
        def wrong_schema(receipt):
            receipt["schema"] = "other/1"

        for name, mode, mutator in (
                ("malformed", "malformed", None),
                ("missing", "none", None),
                ("wrong-schema", "file", wrong_schema)):
            with self.subTest(name=name):
                runner = SignedRouteRunner(self.fixture)
                runner.receipt_mode = mode
                runner.receipt_mutator = mutator
                self.expect_error(
                    runner, "mirror-pr-signed-route-refused", EXIT_UNKNOWN)

    def test_receipt_validation_reports_every_unproven_field(self):
        def setter(path, value, *extra):
            def mutate(receipt):
                target = receipt
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                for extra_path, extra_value in extra:
                    target = receipt
                    for key in extra_path[:-1]:
                        target = target[key]
                    target[extra_path[-1]] = extra_value
            return mutate

        mutations = (
            ("verdict", "verdict", setter(("verdict",), "rejected")),
            ("jobId", "jobId", setter(("jobId",), "f" * 32)),
            ("remoteUrl", "remoteUrl",
             setter(("remoteUrl",), "https://gitlab.example/group/other.git")),
            ("refFull", "refFull", setter(("refFull",), "refs/heads/other")),
            ("baseSha", "baseSha",
             setter(("baseSha",), "short", (("repo", "head"), "short"))),
            ("repo", "repo", setter(("repo", "created"), False)),
            ("repoPath", "repoPath",
             setter(("repo", "path"), str(self.fixture.root / "elsewhere"))),
            ("origin", "origin", setter(("origin", "projectMatches"), False)),
            ("driver", "driverFreshness",
             setter(("driver", "freshness"), "unverified")),
            ("dellDriver", "dellDriverFreshness",
             setter(("dellDriver", "freshness"), "unverified")),
            ("bridge", "bridgeFreshness",
             setter(("bridge", "freshness"), "unverified")),
            ("bundle", "bundle", setter(("bundle", "verified"), False)),
            ("manifest", "manifest", setter(("manifest", "match"), False)),
        )
        for name, expected, mutate in mutations:
            with self.subTest(name=name):
                runner = SignedRouteRunner(self.fixture)
                runner.receipt_mutator = mutate
                error = self.expect_error(
                    runner, "mirror-pr-signed-route-unverified", EXIT_BLOCKED)
                self.assertEqual(error.details.get("fields"), [expected],
                                 error.to_dict())

    def test_receipt_validation_accumulates_all_failing_fields(self):
        def mutate(receipt):
            receipt["jobId"] = "f" * 32
            receipt["refFull"] = "refs/heads/other"
            receipt["bundle"]["verified"] = False

        runner = SignedRouteRunner(self.fixture)
        runner.receipt_mutator = mutate
        error = self.expect_error(
            runner, "mirror-pr-signed-route-unverified", EXIT_BLOCKED)
        self.assertEqual(error.details.get("fields"),
                         ["jobId", "refFull", "bundle"])
        self.assertEqual(error.details.get("job_id"), JOB_ID)

    def test_driver_refusal_maps_exit_code_and_never_validates_receipt(self):
        for driver_code, expected_exit in ((1, EXIT_BLOCKED), (3, EXIT_UNKNOWN)):
            with self.subTest(driver_code=driver_code):
                runner = SignedRouteRunner(self.fixture)
                runner.import_code = driver_code

                def reject(receipt):
                    receipt["verdict"] = "rejected"
                    receipt["reason"] = "source-mismatch"
                    receipt["detail"] = "sealed remote URL differs"

                runner.receipt_mutator = reject
                error = self.expect_error(
                    runner, "mirror-pr-signed-route-refused", expected_exit)
                self.assertEqual(error.details.get("driver_exit"), driver_code)
                self.assertEqual(error.details.get("reason"), "source-mismatch")
                self.assertEqual(
                    [Path(call[1]).name for call in runner.calls],
                    ["dell_request.py", "lan_bridge.py", "dell_first_import.py"])

    def test_rejected_import_without_absence_proof_is_not_a_missing_branch(self):
        runner = SignedRouteRunner(self.fixture)
        runner.import_code = 1

        def reject(receipt):
            receipt["verdict"] = "rejected"
            receipt["reason"] = "source-mismatch"

        runner.receipt_mutator = reject
        self.expect_error(
            runner, "mirror-pr-signed-route-refused", EXIT_BLOCKED)
        self.assertEqual(len(runner.calls), 3)

    def test_missing_branch_is_proven_only_by_signed_refused_export(self):
        runner = SignedRouteRunner(self.fixture)
        runner.import_code = 1

        def missing(receipt):
            receipt["verdict"] = "rejected"
            receipt["reason"] = "base-job-failed"
            receipt["detail"] = "remote-unavailable"

        runner.receipt_mutator = missing
        with self.open_branch(runner) as imported:
            self.assertIsNone(imported)
        self.assert_cleaned(runner)
        self.assertEqual(
            [Path(call[1]).name for call in runner.calls],
            ["dell_request.py", "lan_bridge.py", "dell_first_import.py",
             "lan_bridge.py"])
        self.assertEqual(_arg(runner.calls[-1], "--id"), JOB_ID)

    def test_transport_failure_is_never_mistaken_for_missing_branch(self):
        def bound(**overrides):
            exported = {
                "schema": "dell-lan-first-export/1",
                "outcome": "refused",
                "reason": "ref-absent",
                "detail": "ls-remote reported no ref",
                "refFull": f"refs/heads/{BRANCH}",
                "remoteUrl": self.config["gitlab_remote"],
            }
            exported.update(overrides)
            return exported

        refused = bound(reason="remote-unavailable", detail="ls-remote failed")
        cases = (
            ("fetch-process-failed",
             (1, "", "queue result unavailable"),
             "mirror-pr-remote-observation-failed", EXIT_UNKNOWN),
            ("fetch-malformed",
             (0, "not json", ""),
             "mirror-pr-remote-observation-failed", EXIT_UNKNOWN),
            ("fetch-success-contradiction",
             SignedRouteRunner.fetch_result(bound(), status="ok", exit_code=0),
             "mirror-pr-remote-observation-failed", EXIT_UNKNOWN),
            ("ls-remote-failed",
             SignedRouteRunner.fetch_result(refused),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("no-factual-tip",
             SignedRouteRunner.fetch_result(
                 bound(reason="remote-unavailable", detail="no factual tip")),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("ambiguous-multiple",
             SignedRouteRunner.fetch_result(
                 bound(reason="remote-unavailable", detail="ambiguous ref")),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("wrong-ref",
             SignedRouteRunner.fetch_result(bound(refFull="refs/heads/other")),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("wrong-remote",
             SignedRouteRunner.fetch_result(
                 bound(remoteUrl="https://gitlab.example/group/other.git")),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("missing-binding",
             SignedRouteRunner.fetch_result({
                 "schema": "dell-lan-first-export/1", "outcome": "refused",
                 "reason": "ref-absent", "detail": "ls-remote reported no ref"}),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("old-ambiguous-payload",
             SignedRouteRunner.fetch_result({
                 "schema": "dell-lan-first-export/1", "outcome": "refused",
                 "reason": "remote-unavailable", "detail": "ambiguous ref"}),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("suffix-only",
             SignedRouteRunner.fetch_result(
                 bound(reason="remote-unavailable", detail="no factual tip")),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
            ("non-export-stdout",
             SignedRouteRunner.fetch_result("plain failure"),
             "mirror-pr-remote-observation-failed", EXIT_BLOCKED),
        )
        for name, response, code, exit_code in cases:
            with self.subTest(name=name):
                runner = SignedRouteRunner(self.fixture)
                runner.import_code = 1
                runner.fetch_response = response

                def missing(receipt):
                    receipt["verdict"] = "rejected"
                    receipt["reason"] = "base-job-failed"

                runner.receipt_mutator = missing
                error = self.expect_error(runner, code, exit_code)
                self.assertEqual(error.details.get("job_id"), JOB_ID)

    def test_cleanup_survives_readonly_workspace_and_body_exception(self):
        runner = SignedRouteRunner(self.fixture)
        with self.assertRaisesRegex(RuntimeError, "caller failure"):
            with self.open_branch(runner) as imported:
                self.assertIsNotNone(imported)
                scratch = runner.workspaces[0] / "scratch.tmp"
                scratch.chmod(stat.S_IREAD)
                raise RuntimeError("caller failure")
        self.assert_cleaned(runner)

    def test_leftover_shared_artifact_refused_and_workspace_cleaned(self):
        shared = self.fixture.shared
        (shared / f"first-request-{TOKEN}.json").write_text(
            "stale", encoding="utf-8")
        workspace = Path(self.temp.name) / "forced-workspace"
        workspace.mkdir()
        runner = SignedRouteRunner(self.fixture)
        with mock.patch("t_git.mirror_pr_source.secrets.token_hex",
                        return_value=TOKEN), \
                mock.patch("t_git.mirror_pr_source.tempfile.mkdtemp",
                           return_value=str(workspace)):
            error = self.expect_error(
                runner, "mirror-pr-signed-route-unavailable", EXIT_BLOCKED,
                cleaned=False)
        self.assertIn("first-request-", error.details.get("name", ""))
        self.assertEqual(runner.calls, [])
        self.assertFalse(workspace.exists())


if __name__ == "__main__":
    unittest.main()
