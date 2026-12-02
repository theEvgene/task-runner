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
    def test_passed_for_expected_sha(self) -> None:
        client = make_client(SHA1, [pipe(1, SHA1, "success")],
                             {"1": pipe(1, SHA1, "success")},
                             {1: [job("unit", "success", 11)]})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                        profile_file=write_profile())
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["verdict"], "passed")

    def test_mismatch_for_other_sha(self) -> None:
        client = make_client(SHA1, [pipe(1, SHA1, "success")],
                             {"1": pipe(1, SHA1, "success")},
                             {1: [job("unit", "success", 11)]})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA2,
                                        profile_file=write_profile())
        self.assertNotEqual(code, 0)
        self.assertEqual(payload["verdict"], "mismatch")

    def test_missing_required_check_is_never_passed(self) -> None:
        client = make_client(SHA1, [pipe(1, SHA1, "success")],
                             {"1": pipe(1, SHA1, "success")},
                             {1: [job("unit", "success", 11)]})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                        profile_file=write_profile(("other",)))
        self.assertNotEqual(code, 0)
        self.assertEqual(payload["verdict"], "missing_required_check")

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

    def test_plan_runs_offline(self) -> None:
        client = make_client(SHA1, [], {}, {})
        payload, code = pipeline_verify(client, mr_url=URL, expected_sha=SHA1,
                                        profile_file=write_profile(),
                                        plan_only=True)
        self.assertEqual(code, 0)
        self.assertTrue(payload["planned"])


if __name__ == "__main__":
    unittest.main()
