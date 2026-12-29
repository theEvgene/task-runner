import json
import subprocess
import threading
import unittest
from unittest.mock import patch

from scripts.t_gitlab.core_ci import read_overview
from scripts.t_gitlab.gitlab_client import GitLabClient
from scripts.t_gitlab.models import TGitlabError


class OverviewConcurrency(unittest.TestCase):
    def overview(self, *, synchronize=False, disconnect=False):
        sha = "a" * 40
        calls = []
        mr_reads = []
        mr_group = threading.Barrier(4, timeout=5)
        pipeline_group = threading.Barrier(3, timeout=5)

        def runner(argv, **kwargs):
            path = argv[-1]
            calls.append(path)
            key = path.split("?")[0].split("/")[-1]
            if key == "42":
                mr_reads.append(len(calls))
            elif synchronize and ("&page=" not in path or path.endswith("&page=1")):
                group = mr_group if "/merge_requests/" in path else pipeline_group
                group.wait()
            if disconnect and key == "7":
                return subprocess.CompletedProcess(argv, 1, "", "connection reset")
            data = {
                "42": {"sha": sha, "iid": 42, "state": "opened"},
                "approvals": {"approved_by": [], "approvals_left": 0},
                "approval_state": {"rules": []},
                "pipelines": [{"id": 7, "sha": sha}],
                "7": {"id": 7, "sha": sha, "status": "success"},
            }.get(key, [])
            if key == "jobs":
                page = int(path.rsplit("=", 1)[1])
                data = [{"id": i, "name": str(i), "commit": {"id": sha}, "status": "success"}
                        for i in range((page - 1) * 100, min(page * 100, 1000))]
            elif "page=2" in path:
                data = []
            return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

        result = read_overview(
            GitLabClient(runner=runner),
            mr_url="https://gitlab.example.com/group/proj/-/merge_requests/42",
            include_advisory=False,
        )
        self.assertEqual(mr_reads, [1, len(calls)])
        self.assertEqual(len(calls), 20)
        return result, sorted(calls)

    def test_slow_reads_overlap_and_match_thread_limited_execution(self):
        parallel = self.overview(synchronize=True)
        self.assertEqual(parallel[0][1], 0)
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")):
            self.assertEqual(self.overview(), parallel)

    def test_pipeline_disconnect_propagates_after_workers_finish(self):
        with self.assertRaisesRegex(TGitlabError, "connection reset"):
            self.overview(synchronize=True, disconnect=True)
