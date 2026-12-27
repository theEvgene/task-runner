"""Read budgets and output parity for MR summaries."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitlab_fakes import FakeGitLab, KEY1, SHA1, SHA2, URL1, URL2, add_success_pipeline
from t_gitlab import core_summary


class CountingClient(FakeGitLab):
    def __init__(self, case):
        super().__init__()
        self.calls = []
        self.case = case
        self.head_reads = 0
        self.add_mr(KEY1, SHA1)
        add_success_pipeline(self, KEY1, SHA1)
        self.jobs[7] = [{"id": 70, "commit": {"id": SHA1}, "name": "unit", "status": "success"}]
        if case == "child":
            self.details[8] = dict(self.details[7], id=8, status="failed")
            self.jobs[8] = [{"id": 80, "name": "browser", "status": "failed"}]
        if case in ("failed", "empty", "throw", "mixed"):
            self.jobs[7][0]["status"] = "failed"
            self.details[7]["status"] = self.pipelines[KEY1][0]["status"] = "failed"

    def get(self, host, path):
        self.calls.append(("get", host, path))
        if path.endswith("/status_checks"):
            if self.case == "denied":
                raise PermissionError()
            return {} if self.case == "malformed" else []
        row = super().get(host, path)
        if path.endswith("/merge_requests/11"):
            self.head_reads += 1
            if self.case == "drift" and self.head_reads == 4:
                row["sha"] = SHA2
        return row

    def paginate(self, host, path):
        self.calls.append(("paginate", host, path))
        return super().paginate(host, path)

    def get_page(self, host, path):
        self.calls.append(("page", host, path))
        if self.case == "child" and "/7/bridges?" in path:
            return [{"name": "child", "downstream_pipeline": {"id": 8}}], {}
        return super().paginate(host, path)["items"], {}

    def get_text(self, host, path):
        self.calls.append(("text", host, path))
        if self.case == "throw":
            raise PermissionError()
        return "" if self.case == "empty" else "ERROR: job failed"


def inputs(tmp, case):
    profile = Path(tmp) / "checks.json"
    checks = {"required_jobs": ["absent" if case == "missing" else "unit"]}
    if case == "child":
        checks["child_pipelines"] = [{"name": "child", "required_jobs": ["browser"]}]
    profile.write_text(json.dumps({} if case == "invalid" else checks))
    return dict(mr_urls=[URL1, URL2] if case == "mixed" else [URL1],
                profile_file=None if case == "no_profile" else str(profile))


def with_defaults(function, flag):
    def call(*args, **kwargs):
        kwargs.pop(flag, None)
        return function(*args, **kwargs)
    return call


class SummaryReads(unittest.TestCase):
    def test_only_discarded_reads_removed(self):
        overview = core_summary.read_overview
        verify = core_summary.pipeline_verify
        for case in ("success", "failed", "empty", "throw", "denied", "malformed",
                     "child", "missing", "drift", "invalid", "no_profile", "mixed"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                kwargs = inputs(tmp, case)
                baseline = CountingClient(case)
                with patch.object(core_summary, "read_overview", with_defaults(overview, "include_advisory")), \
                     patch.object(core_summary, "pipeline_verify", with_defaults(verify, "include_diagnosis")):
                    expected = core_summary.summarize_mrs(baseline, **kwargs)
                payload, code = expected
                if case == "success":
                    self.assertEqual(code, 0)
                    self.assertEqual(len(baseline.calls), 19)
                    self.assertIn("merge-mr", str(payload["next_actions"]))
                if case == "failed":
                    self.assertEqual(len(baseline.calls), 20)
                if case == "mixed":
                    self.assertEqual([r["outcome"] for r in payload["results"]], ["incomplete", "unavailable"])
                if case in ("missing", "drift", "invalid", "child"):
                    self.assertNotEqual(code, 0)
                traces = [c for c in baseline.calls if c[2].endswith("/trace")]
                checks = [c for c in baseline.calls if c[2].endswith("/status_checks")]
                self.assertEqual(len(checks), 1)
                self.assertEqual(len(traces), int(case in ("failed", "empty", "throw", "child", "mixed")))
                for skip_checks, skip_trace in ((True, False), (False, True), (True, True)):
                    client = CountingClient(case)
                    read = overview if skip_checks else with_defaults(overview, "include_advisory")
                    gate = verify if skip_trace else with_defaults(verify, "include_diagnosis")
                    with patch.object(core_summary, "read_overview", read), \
                         patch.object(core_summary, "pipeline_verify", gate):
                        actual = core_summary.summarize_mrs(client, **kwargs)
                    self.assertEqual(actual, expected)
                    omitted = (checks if skip_checks else []) + (traces if skip_trace else [])
                    self.assertEqual(client.calls, [c for c in baseline.calls if c not in omitted])

    def test_standalone_defaults(self):
        overview, _ = core_summary.read_overview(CountingClient("failed"), mr_url=URL1)
        self.assertIn("diagnostics", overview)
        for case in ("failed", "throw"):
            gate, _ = core_summary.pipeline_verify(
                CountingClient(case), mr_url=URL1, expected_sha=SHA1, profile={"required_jobs": ["unit"]}
            )
            self.assertEqual(gate["diagnosis"]["log_available"], case == "failed")
            if case == "throw":
                self.assertEqual(gate["diagnosis"]["decision_reason"], "log_unavailable")
