"""One offline MR with a resolvable discussion and a retriable required job."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

from tests.t_gitlab.gitlab_fakes import FakeGitLab, KEY1, SHA1, URL1
from t_gitlab.models import TGitlabError
from t_gitlab.remediation_guard import discussion_digest


class RemediationGitLab(FakeGitLab):
    def __init__(self):
        super().__init__()
        self.add_mr(KEY1, SHA1)
        self.approve()
        self.discussions[KEY1] = [{"id": "thread1", "notes": [
            {"id": 71, "body": "Handle empty input", "author": {"username": "reviewer"},
             "system": False, "resolvable": True, "resolved": False}]}]
        self.pipelines[KEY1] = [{"id": 8, "sha": SHA1, "status": "failed"}]
        self.details[8] = {"id": 8, "sha": SHA1, "status": "failed"}
        self.jobs[8] = [{"id": 80, "name": "unit", "stage": "test", "status": "failed", "retried": False,
                         "pipeline": {"id": 8}, "commit": {"id": SHA1}, "allow_failure": False}]
        self.writes = []
        self.reads = 0
        self.retry_status = "success"
        self.lose_retry_ack = False
        self.fail_new_job_read = False
        self.after_resolve = None

    def approve(self, present=True):
        self.approvals[KEY1] = {"approved_by": [{"user": {"username": "reviewer"}}] if present else [],
                               "approvals_left": 0 if present else 1}
        self.rules[KEY1] = {"rules": [{"name": "review", "approvals_required": 1, "approved": present}]}

    def get(self, host, path):
        self.reads += 1
        bare = path.split("?")[0]
        if bare.endswith("/pipelines/8/jobs"):
            return copy.deepcopy([item for item in self.jobs[8] if not item.get("retried")])
        if bare.endswith("/pipelines/8/bridges"):
            return []
        job = re.fullmatch(r"/projects/team%2Fapp/jobs/(\d+)", path)
        if job:
            jid = int(job.group(1))
            if jid == 81 and self.fail_new_job_read:
                self.fail_new_job_read = False
                raise TGitlabError("network_lost", "Offline readback interruption", exit_code=1)
            return copy.deepcopy(next(item for item in self.jobs[8] if item["id"] == jid))
        if path.endswith("/discussions/thread1"):
            return copy.deepcopy(self.discussions[KEY1][0])
        return copy.deepcopy(super().get(host, path))

    def put(self, host, path, body=None):
        if path.endswith("/discussions/thread1"):
            self.writes.append(("resolve", "thread1"))
            for note in self.discussions[KEY1][0]["notes"]:
                if note["resolvable"]:
                    note["resolved"] = body["resolved"]
            if self.after_resolve:
                self.after_resolve()
            return copy.deepcopy(self.discussions[KEY1][0])
        raise AssertionError(f"Unexpected write: {path}")

    def post(self, host, path, body=None):
        if path.endswith("/jobs/80/retry"):
            self.writes.append(("retry", 80))
            self.jobs[8][0]["retried"] = True
            new = {**copy.deepcopy(self.jobs[8][0]), "id": 81, "status": self.retry_status, "retried": False}
            self.jobs[8].append(new)
            self.details[8]["status"] = self.pipelines[KEY1][0]["status"] = self.retry_status
            if self.lose_retry_ack:
                raise TGitlabError("network_lost", "Offline acknowledgement interruption", exit_code=1)
            return copy.deepcopy(new)
        raise AssertionError(f"Unexpected write: {path}")


def inputs(root: Path, fake: RemediationGitLab):
    profile = root / "checks.json"
    profile.write_text(json.dumps({"schema": "pipeline-observer-checks/1", "required_jobs": ["unit"]}), encoding="utf-8")
    decisions = root / "decisions.json"
    decisions.write_text(json.dumps({"schema": "t-gitlab-remediation/1", "mr_url": URL1, "expected_sha": SHA1,
        "discussions": [{"id": "thread1", "sha256": discussion_digest(fake.discussions[KEY1][0]), "addressed": True}],
        "jobs": [{"id": 80, "pipeline_id": 8, "safe_to_retry": True}]}), encoding="utf-8")
    common = ["--state-dir", str(root / "state"), "--log-file", str(root / "calls.jsonl")]
    command = ["remediate-mr", "--url", URL1, "--expected-sha", SHA1,
               "--profile-file", str(profile), "--decisions-file", str(decisions), "--op-id", "remediation-test", *common]
    return command, common, decisions, profile
