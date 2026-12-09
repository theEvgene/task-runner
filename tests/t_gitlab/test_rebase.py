"""Unit tests for AC11 (`t-gitlab rebase`) covering ancestry, conflicts, drift, and safe resume."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (SCRIPTS_DIR, SCRIPTS_DIR / "lan_bridge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import lan_bridge as bridge  # noqa: E402
from bridge_target_fixtures import parser_double  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402

PRE_SRC = "a" * 40
TGT_TIP = "1" * 40
TGT_TIP_2 = "2" * 40
REBASED_SRC = "9" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/88"


class FakeRebaseAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.rebase_put_count = 0
        self.target_tip = TGT_TIP
        self.source_tip = PRE_SRC
        self.merge_base_id: str | None = "0" * 40
        self.use_compare_fallback = False
        self.compare_behind: list[dict[str, Any]] = [{"id": TGT_TIP}]
        self.conflict = False
        self.async_in_progress = False
        self.mr: dict[str, Any] = {
            "iid": 88,
            "web_url": MR_URL,
            "state": "opened",
            "source_branch": "feat/ac11",
            "target_branch": "main",
            "sha": PRE_SRC,
            "diverged_commits_count": 2,
            "has_conflicts": False,
            "rebase_in_progress": False,
            "merge_error": None,
        }

    def __call__(self, argv: list[str], *, input: Any = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        self.calls.append((method, path))

        if path.startswith("/projects/org%2Fsvc/merge_requests/88") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.mr), stderr="")
        if path.endswith("/repository/branches/main"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"commit": {"id": self.target_tip}}), stderr="")
        if path.endswith("/repository/branches/feat%2Fac11"):
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"commit": {"id": self.source_tip}}), stderr="")
        if "/repository/merge_base" in path:
            if self.use_compare_fallback:
                return subprocess.CompletedProcess(argv, 1, stdout=json.dumps({"message": "404 Not Found"}), stderr="HTTP 404 Not Found")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": self.merge_base_id}), stderr="")
        if "/repository/compare" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"commits": self.compare_behind}), stderr="")
        if path.endswith("/merge_requests/88/rebase") and method == "PUT":
            self.rebase_put_count += 1
            if self.conflict:
                self.mr["has_conflicts"] = True
                return subprocess.CompletedProcess(argv, 1, stdout=json.dumps({"message": "Merge conflict"}), stderr="HTTP 409 Conflict")
            if self.async_in_progress:
                self.mr["rebase_in_progress"] = True
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"rebase_in_progress": True}), stderr="")
            self.mr["sha"] = REBASED_SRC
            self.source_tip = REBASED_SRC
            self.mr["diverged_commits_count"] = 0
            self.merge_base_id = self.target_tip
            self.compare_behind = []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"rebase_in_progress": False}), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 Unexpected {method} {path}")


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class RebaseAC11Tests(unittest.TestCase):
    def test_rebase_plan_and_already_up_to_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_plan, o_plan = _cli(["rebase", "--url", MR_URL, "--expected-sha", PRE_SRC, "--plan", *common], None)
            self.assertEqual(c_plan, 0)
            self.assertTrue(o_plan["planned"])
            self.assertEqual(o_plan["expected_sha"], PRE_SRC)

            api = FakeRebaseAPI()
            api.mr["diverged_commits_count"] = 0
            api.merge_base_id = TGT_TIP
            c_up, o_up = _cli(["rebase", "--url", MR_URL, "--expected-sha", PRE_SRC, *common], GitLabClient(runner=api))
            self.assertEqual(c_up, 0)
            self.assertTrue(o_up["already_up_to_date"])
            self.assertTrue(o_up["ancestry_verified"])
            self.assertEqual(api.rebase_put_count, 0)

    def test_rebase_async_poll_resume_compare_fallback_and_no_duplicate_put(self) -> None:
        api = FakeRebaseAPI()
        api.async_in_progress = True
        api.use_compare_fallback = True
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]
            c_wait, o_wait = _cli(["rebase", "--url", MR_URL, "--expected-sha", PRE_SRC, "--op-id", "op-rb-1", *common], client)
            self.assertEqual(c_wait, 5)
            self.assertEqual(o_wait["error"]["code"], "rebase_in_progress")
            self.assertEqual(o_wait["next_actions"][0]["kind"], "resume")
            self.assertEqual(api.rebase_put_count, 1)

            # Finish rebase on server, then resume via op-id -> compare fallback verifies ancestry with zero extra PUTs
            api.mr["rebase_in_progress"] = False
            api.mr["sha"] = REBASED_SRC
            api.source_tip = REBASED_SRC
            api.compare_behind = []
            c_ok, o_ok = _cli(["resume", "--op-id", "op-rb-1", *common], client)
            self.assertEqual(c_ok, 0)
            self.assertTrue(o_ok["reconciled"])
            self.assertTrue(o_ok["ancestry_verified"])
            self.assertEqual(o_ok["source_branch"], "feat/ac11")
            self.assertEqual(o_ok["target_branch"], "main")
            self.assertEqual(o_ok["observed_source_sha"], REBASED_SRC)
            self.assertEqual(o_ok["target_tip_sha"], TGT_TIP)
            self.assertEqual(api.rebase_put_count, 1)

    def test_rebase_conflict_target_drift_and_branch_rename_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--log-file", str(Path(tmp) / "l.jsonl")]

            api_conf = FakeRebaseAPI()
            api_conf.conflict = True
            c_conf, o_conf = _cli(["rebase", "--url", MR_URL, "--op-id", "op-conf", *common], GitLabClient(runner=api_conf))
            self.assertEqual(c_conf, 4)
            self.assertEqual(o_conf["error"]["code"], "rebase_conflict")

            api_drift = FakeRebaseAPI()
            c_sha, o_sha = _cli(["rebase", "--url", MR_URL, "--expected-sha", "f" * 40, "--op-id", "op-drift", *common], GitLabClient(runner=api_drift))
            self.assertEqual(c_sha, 1)
            self.assertEqual(o_sha["error"]["code"], "sha_mismatch")

            # Target tip moves mid-async rebase -> exit 4 target_branch_drifted
            api_tgt = FakeRebaseAPI()
            api_tgt.async_in_progress = True
            c1, _ = _cli(["rebase", "--url", MR_URL, "--op-id", "op-tgtdrift", *common], GitLabClient(runner=api_tgt))
            self.assertEqual(c1, 5)
            api_tgt.mr["rebase_in_progress"] = False
            api_tgt.mr["sha"] = REBASED_SRC
            api_tgt.source_tip = REBASED_SRC
            api_tgt.merge_base_id = TGT_TIP  # rebased onto TGT_TIP, not TGT_TIP_2 -> target_branch_drifted
            api_tgt.target_tip = TGT_TIP_2
            orig_mb = api_tgt.mr

            class _TargetDriftAPI(FakeRebaseAPI):
                pass

            # Ensure merge_base returns TGT_TIP for TGT_TIP ancestor check and old base for TGT_TIP_2
            def _drift_runner(argv: list[str], *, input: Any = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                path = argv[-1]
                if "/repository/merge_base" in path:
                    if TGT_TIP_2 in path:
                        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": TGT_TIP}), stderr="")
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": TGT_TIP}), stderr="")
                return api_tgt(argv, input=input, **kwargs)

            _ = orig_mb
            c2, o2 = _cli(["resume", "--op-id", "op-tgtdrift", *common], GitLabClient(runner=_drift_runner))
            self.assertEqual(c2, 4)
            self.assertEqual(o2["error"]["code"], "target_branch_drifted")

            # Branch rename mid-flight -> exit 1 branch_name_drift
            api_br = FakeRebaseAPI()
            api_br.async_in_progress = True
            _cli(["rebase", "--url", MR_URL, "--op-id", "op-brdrift", *common], GitLabClient(runner=api_br))
            api_br.mr["rebase_in_progress"] = False
            api_br.mr["target_branch"] = "release/v2"
            c_br, o_br = _cli(["resume", "--op-id", "op-brdrift", *common], GitLabClient(runner=api_br))
            self.assertEqual(c_br, 1)
            self.assertEqual(o_br["error"]["code"], "branch_name_drift")

    def test_rebase_bridge_crash_resume_dispatches_reconcile_without_duplicate_put(self) -> None:
        with parser_double(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q = root / "q"
            q.mkdir()
            kf = root / "k.key"
            key = b"0123456789abcdef0123456789abcdef"
            kf.write_bytes(key)
            cfg = root / "lan.json"
            cfg.write_text(
                json.dumps(
                    {
                        "schema": "task-runner/lan-bridge-config/1",
                        "queue_dir": str(q),
                        "key_file": str(kf),
                        "key_format": "raw",
                        "lenovo_python": r"C:\fixture\python.exe",
                        "lenovo_checkout": r"C:\fixture\task-runner",
                        "wait_seconds": 10.0,
                        "poll_seconds": 0.05,
                    }
                ),
                encoding="utf-8",
            )
            dead_jid = "b" * 32
            bridge.publish(
                str(q / "jobs"),
                dead_jid,
                bridge.seal(bridge.build_job_payload(job_id=dead_jid, command="echo rb", working_directory=r"C:\fixture\task-runner"), key),
            )
            bridge.publish(
                str(q / "results"),
                dead_jid,
                bridge.seal(bridge.build_result_payload(job_id=dead_jid, status="failed", exit_code=1, stdout="", stderr="segfault"), key),
            )
            state_dir = root / "state"
            from t_gitlab.state import StateStore

            StateStore(state_dir).upsert_operation(
                "op-br-rb",
                {
                    "command": "rebase",
                    "mode": "bridge",
                    "params": {"url": MR_URL, "expected_sha": PRE_SRC},
                    "pre_write": {"source_branch": "feat/ac11", "target_branch": "main", "pre_source_sha": PRE_SRC, "pre_target_tip_sha": TGT_TIP},
                    "status": "unknown",
                    "job_id": dead_jid,
                },
            )

            orig_fetch = bridge.fetch_result

            def _fake_fetch(qdir: str, k: bytes, jid: str, **kwargs: Any) -> dict[str, Any]:
                if jid != dead_jid:
                    raw_req = bridge.read(str(Path(qdir) / "jobs"), jid)
                    req = bridge.open_envelope(raw_req, k, "job", jid)
                    self.assertIn("resume", req["command"])
                    bridge.publish(
                        str(Path(qdir) / "results"),
                        jid,
                        bridge.seal(
                            bridge.build_result_payload(
                                job_id=jid,
                                status="completed",
                                exit_code=0,
                                stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "rebase", "source_branch": "feat/ac11", "target_branch": "main", "ancestry_verified": True, "observed_source_sha": REBASED_SRC}),
                            ),
                            k,
                        ),
                    )
                return orig_fetch(qdir, k, jid, **kwargs)

            bridge.fetch_result = _fake_fetch
            try:
                c_res, o_res = _cli(["resume", "--op-id", "op-br-rb", "--config", str(cfg), "--state-dir", str(state_dir), "--log-file", str(root / "l.jsonl")])
            finally:
                bridge.fetch_result = orig_fetch
            _ = hashlib.sha256
            self.assertEqual(c_res, 0)
            self.assertTrue(o_res["resumed"])
            self.assertTrue(o_res["ancestry_verified"])


if __name__ == "__main__":
    unittest.main()
