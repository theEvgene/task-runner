"""pipeline-verify through t-gitlab: strict SHA + profile gate, no legacy client."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_gitlab.core_gate import pipeline_verify  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402


SHA1, SHA2 = "a" * 40, "b" * 40
URL = "https://gitlab.example/team/app/-/merge_requests/7"
BASE = "/projects/team%2Fapp/merge_requests/7"


def pipe(pid: int, sha: str, state: str) -> dict:
    return {"id": pid, "sha": sha, "status": state,
            "web_url": f"https://gitlab.example/team/app/-/pipelines/{pid}"}


def job(name: str, state: str, job_id: int) -> dict:
    return {"id": job_id, "name": name, "status": state, "stage": "test",
            "web_url": f"https://gitlab.example/team/app/-/jobs/{job_id}"}


class FakeRunner:
    def __init__(self, mr_sha: str, pipelines: list, details: dict, jobs: dict):
        self.mr_sha = mr_sha
        self.pipelines = pipelines
        self.details = details
        self.jobs = jobs

    def __call__(self, argv, **kwargs):
        import json
        import subprocess

        path = argv[-1]
        if path == f"{BASE}":
            payload = {"sha": self.mr_sha, "web_url": URL}
        elif path == f"{BASE}/pipelines":
            payload = self.pipelines
        elif "/pipelines/" in path and path.endswith("/jobs?per_page=100"):
            pid = int(path.split("/pipelines/")[1].split("/")[0])
            payload = list(self.jobs.get(pid, []))
        elif "/pipelines/" in path and path.endswith("/bridges?per_page=100"):
            payload = []
        elif "/pipelines/" in path:
            pid = int(path.rsplit("/", 1)[1])
            payload = dict(self.details[str(pid)])
        else:
            raise AssertionError(f"unexpected path {path}")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")


def make_client(mr_sha: str, pipelines: list, details: dict, jobs: dict) -> GitLabClient:
    return GitLabClient(runner=FakeRunner(mr_sha, pipelines, details, jobs))


def write_profile(jobs: tuple = ("unit",)) -> str:
    import json

    tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump({"schema": "pipeline-observer-checks/1", "required_jobs": list(jobs)}, tmp)
    tmp.close()
    return tmp.name


class PipelineVerifyTests(unittest.TestCase):
    def test_final_head_missing_is_unavailable(self):
        class Client:
            reads = 0

            def get(self, host, path):
                if path == BASE:
                    self.reads += 1
                    return {"sha": SHA1} if self.reads == 1 else {}
                if path.endswith('/pipelines'):
                    return []
                return {}

            def paginate(self, host, path):
                return {"items": [], "completeness": {"comprehensive": True}}

        profile = write_profile()
        self.addCleanup(Path(profile).unlink)
        payload, code = pipeline_verify(Client(), mr_url=URL, expected_sha=SHA1,
                                        profile_file=profile)
        self.assertNotEqual(code, 0)
        self.assertEqual(payload['verdict'], 'unavailable')

    def test_pending_pipeline_still_collects_review_and_rejects_malformed_fields(self):
        class Client:
            notes = [None]

            def get(self, host, path):
                if path == BASE:
                    return {"sha": SHA1, "detailed_merge_status": "not_approved"}
                if path.endswith("/pipelines"):
                    return []
                if path.endswith("/approvals"):
                    return {"approved_by": []}
                return {"rules": [{"name": "review", "approvals_required": -1, "approved": False}]}

            def paginate(self, host, path):
                return {"items": [{"notes": self.notes}], "completeness": {"comprehensive": True}}

        client = Client()
        profile = write_profile()
        self.addCleanup(Path(profile).unlink)
        for note in (None, {"resolvable": "false", "resolved": False}):
            with self.subTest(note=note):
                client.notes = [note]
                payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1, profile_file=profile)
                self.assertNotEqual(code, 0)
                self.assertEqual(payload["verdict"], "pending")
                self.assertEqual(payload["discussions"]["status"], "unknown")
                self.assertIsNone(payload["approval_evidence"]["required_rules"])
                self.assertEqual(payload["mergeability"]["block_reason"], "not_approved")

    def test_passed_for_expected_sha(self) -> None:
        client = make_client(SHA1, [pipe(1, SHA1, "success")],
                             {"1": pipe(1, SHA1, "success")},
                             {1: [job("unit", "success", 11)]})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                        profile_file=write_profile())
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["verdict"], "passed")

    def test_unavailable_approvals_preserve_ci_verdict_and_unknown_evidence(self):
        from unittest.mock import patch
        from t_gitlab.models import TGitlabError

        class Client:
            def __init__(self, failure):
                self.failure = failure
                self.paths = []

            def get(self, host, path):
                self.paths.append(path)
                if path == BASE:
                    return {"sha": SHA1, "detailed_merge_status": "not_approved"}
                if path == BASE + "/pipelines":
                    return [pipe(1, SHA1, "success")]
                if path == BASE + "/approvals":
                    raise self.failure
                if path == BASE + "/approval_state":
                    return {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
                if path.endswith("/jobs?per_page=100"):
                    return [job("unit", "success", 11)]
                if path.endswith("/bridges?per_page=100"):
                    return []
                return pipe(1, SHA1, "success")

            def paginate(self, host, path):
                return {"items": [], "completeness": {"comprehensive": True}}

        for corporate, failure, error_code in (
            (False, AssertionError("unexpected path"), "approval_read_unavailable"),
            (False, TGitlabError("endpoint_unavailable", "unavailable"), "endpoint_unavailable"),
            (True, TGitlabError("devplatform_unavailable", "unavailable"), "devplatform_unavailable"),
        ):
            with self.subTest(corporate=corporate, error_code=error_code):
                client = Client(failure)
                url = URL.replace("gitlab.example", "gitlab.tcsbank.ru") if corporate else URL
                with patch("t_gitlab.devplatform.read_devplatform", side_effect=failure) as read:
                    payload, code = pipeline_verify(client, mr_url=url, expected_sha=SHA1,
                                                    profile={"required_jobs": ["unit"]})
                self.assertEqual((code, payload["verdict"]), (0, "passed"))
                evidence = payload["approval_evidence"]
                self.assertEqual(evidence["sha"], SHA1)
                self.assertIsNone(evidence["approvers"])
                self.assertEqual(evidence["read_error"], error_code)
                self.assertEqual(evidence["required_rules"], [{"name": "review", "satisfied": False}])
                self.assertEqual(payload["discussions"]["unresolved_count"], 0)
                self.assertEqual(payload["mergeability"]["block_reason"], "not_approved")
                if corporate:
                    read.assert_called_once_with(client, "team%2Fapp", 7, SHA1)
                    self.assertNotIn(BASE + "/approvals", client.paths)
                    self.assertEqual(evidence["source"], "devplatform")
                    self.assertEqual(evidence["reason"], error_code)
                else:
                    read.assert_not_called()
                    self.assertIn(BASE + "/approvals", client.paths)
                    self.assertEqual(evidence["reason"], "approval_evidence_incomplete")

    def test_mismatch_for_other_sha(self) -> None:
        client = make_client(SHA1, [pipe(1, SHA1, "success")],
                             {"1": pipe(1, SHA1, "success")},
                             {1: [job("unit", "success", 11)]})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA2,
                                        profile_file=write_profile())
        self.assertNotEqual(code, 0)
        self.assertEqual(payload["verdict"], "mismatch")

    def test_missing_required_check_is_never_passed(self) -> None:
        for state, expected in (("success", "missing_required_check"), ("unknown", "unavailable")):
            with self.subTest(state=state):
                client = make_client(SHA1, [pipe(1, SHA1, state)], {"1": pipe(1, SHA1, state)},
                                     {1: [job("unit", "success", 11)]})
                payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                                profile_file=write_profile(("other",)))
                self.assertNotEqual(code, 0)
                self.assertEqual(payload["verdict"], expected)

    def test_review_is_pinned_and_discarded_on_drift(self) -> None:
        class Client:
            def __init__(self, drift):
                self.reads = 0
                self.drift = drift
            def get(self, host, path):
                if path == BASE:
                    self.reads += 1
                    return {"sha": SHA2 if self.drift and self.reads == 2 else SHA1,
                            "detailed_merge_status": "not_approved"}
                if path == BASE + "/pipelines":
                    return [pipe(1, SHA1, "success")]
                if path.endswith("/approvals"):
                    return {"approved_by": []}
                if path.endswith("/approval_state"):
                    return {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
                if path.endswith("/jobs?per_page=100"):
                    return [job("unit", "success", 11)]
                if path.endswith("/bridges?per_page=100"):
                    return []
                return pipe(1, SHA1, "success")
            def paginate(self, host, path):
                return {"items": [], "completeness": {"comprehensive": True}}
        for drift in (False, True):
            payload, code = pipeline_verify(Client(drift), mr_url=URL, expected_sha=SHA1,
                                             profile={"required_jobs": ["unit"]})
            if drift:
                self.assertNotEqual(code, 0)
                self.assertIsNone(payload["approval_evidence"])
                self.assertIsNone(payload["discussions"]["unresolved_count"])
            else:
                self.assertEqual(code, 0)
                self.assertFalse(payload["approval_evidence"]["required_rules"][0]["satisfied"])
                self.assertEqual(payload["discussions"]["unresolved_count"], 0)
                self.assertEqual(payload["mergeability"]["block_reason"], "not_approved")

    def test_cli_monitor_child_lifecycle_and_terminal_bridge(self) -> None:
        import contextlib
        import io
        import json
        from unittest.mock import patch
        from t_gitlab.cli import main
        from t_gitlab import cli_exec, status_monitor

        real = cli_exec.pipeline_verify
        for case in ("sequence", "failed", "canceled", "skipped"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                paths, frames, sleeps = [], [], []
                class Client:
                    def get_page(self, host, path):
                        more = case == "sequence" and "/1/jobs?" in path and "page=2" not in path
                        return self.get(host, path), {"X-Next-Page": "2" if more else ""}

                    def get(self, host, path):
                        paths.append(path)
                        n = len(frames)
                        if path == BASE:
                            return {"sha": SHA1}
                        if path == BASE + "/pipelines" or path.endswith("/1"):
                            parent = pipe(1, SHA1, "success" if case == "sequence" and n >= 2 else "running")
                            return [parent] if path.endswith("/pipelines") else parent
                        if path.endswith("/2"):
                            return pipe(2, SHA1, "running" if n == 1 else "success")
                        if "/bridges?" in path:
                            if case != "sequence":
                                return [{"name": "child", "status": case, "downstream_pipeline": None}]
                            return [] if n == 0 else [{"name": "child", "downstream_pipeline": {"id": 2}}]
                        if "/jobs?" in path:
                            if case == "sequence" and "/1/" in path and "page=2" not in path:
                                return [job("other", "success", 100)]
                            if "/2/" in path:
                                return [job("browser", "waiting_for_callback" if n == 1 else "success", 7)]
                            return [job("unit", "canceling" if case == "sequence" and n == 0 else "success", 8)]
                        raise AssertionError(path)
                def traced(*args, **kwargs):
                    result = real(*args, **kwargs)
                    frames.append((result[0]["verdict"], len(paths)))
                    return result
                profile = Path(tmp) / "profile.json"
                profile.write_text(json.dumps({"required_jobs": ["unit"], "child_pipelines": [{"name": "child", "required_jobs": ["browser"]}]}))
                output = io.StringIO()
                with contextlib.redirect_stdout(output), patch.object(cli_exec, "pipeline_verify", traced), patch.object(status_monitor.time, "sleep", sleeps.append):
                    main(["pipeline-verify", "--url", URL, "--expected-sha", SHA1, "--profile-file", str(profile), "--max-polls", "4", "--interval-seconds", "2", "--state-dir", str(Path(tmp) / "state"), "--log-file", str(Path(tmp) / "log")], client=Client())
                self.assertEqual(len(frames), 3 if case == "sequence" else 1)
                self.assertEqual(sleeps, [2, 2] if case == "sequence" else [])
                self.assertEqual(len(paths), frames[-1][1])
                if case == "sequence":
                    self.assertEqual(sum(p.endswith("/1/jobs?per_page=100&page=2") for p in paths), 3)
                self.assertEqual(json.loads(output.getvalue())["verdict"], "passed" if case == "sequence" else case)

    def test_bridge_poll_budget_before_signed_submit(self) -> None:
        import contextlib
        import io
        import json
        import os
        from t_gitlab.cli import main
        from t_gitlab.bridge_stage import bridge

        for polls, interval, submitted in ((1, 0, True), (2, 1, False)):
            with self.subTest(polls=polls), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                queue = root / "queue"
                (queue / "jobs").mkdir(parents=True)
                (queue / "results").mkdir()
                key = os.urandom(32)
                (root / "key").write_bytes(key)
                shared = root / "shared"
                shared.mkdir()
                profile = root / "profile.json"
                profile.write_text(json.dumps({"required_jobs": ["unit"]}))
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = main(["pipeline-verify", "--mode", "bridge", "--url", URL, "--expected-sha", SHA1, "--profile-file", str(profile), "--max-polls", str(polls), "--interval-seconds", str(interval), "--job-timeout", "20", "--queue", str(queue), "--key-file", str(root / "key"), "--lenovo-python", str(root / "python.exe"), "--lenovo-checkout", str(root / "repo"), "--shared-dell-dir", str(shared), "--shared-lenovo-dir", str(shared), "--state-dir", str(root / "state"), "--log-file", str(root / "log"), "--wait", "0.01", "--poll", "0.01"])
                files = list((queue / "jobs").glob("*.json"))
                self.assertEqual(len(files), int(submitted))
                result = json.loads(output.getvalue())
                if submitted:
                    payload = bridge.open_envelope(files[0].read_bytes(), key, "job", files[0].stem)
                    self.assertEqual(payload["timeout_seconds"], 20)
                    self.assertEqual(result["error"]["code"], "bridge_fetch_timeout")
                else:
                    self.assertEqual(result["error"]["code"], "bridge_poll_budget_exceeded")
                self.assertNotEqual(code, 0)

    def test_plan_runs_offline(self) -> None:
        client = make_client(SHA1, [], {}, {})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                        profile_file=write_profile(),
                                        plan_only=True)
        self.assertEqual(code, 0)
        self.assertTrue(payload["planned"])


if __name__ == "__main__":
    unittest.main()
