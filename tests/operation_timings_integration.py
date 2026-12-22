"""Integration tests for operation-timings/1 CLI, loggers, and concurrent writers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) in sys.path:
    sys.path.remove(str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS))

import operation_timings as ot  # noqa: E402

BASE = datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc)


def ts(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def ev(**kw):
    data = {
        "run_id": "run-1",
        "op_id": "op-1",
        "attempt_id": "1",
        "action_type": "stage",
        "tool": "t-lan",
        "host": "dell",
        "started_at": ts(0),
        "duration_ms": 1000,
        "outcome": "ok",
    }
    data.update(kw)
    return data


class OperationTimingsIntegrationTests(unittest.TestCase):
    def test_help_json_is_structured_and_human_help_uses_same_metadata(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "t-timings.py"), "--help", "--json"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], ot.SCHEMA)
        self.assertTrue(payload["ok"])
        self.assertEqual(set(payload["commands"]), {"runs", "summary", "events"})
        self.assertFalse(payload["permissions"]["interactive"])
        self.assertFalse(payload["permissions"]["mutates"])
        human = subprocess.run(
            [sys.executable, str(SCRIPTS / "t-timings.py"), "--help"],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("python scripts/t-timings.py --help --json", human.stdout)
        self.assertIn("Commands:", human.stdout)


    def test_cli_machine_readable_summary_and_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            for event in [
                ev(op_id="op-1", stage="submission", started_at=ts(0), duration_ms=1000),
                ev(op_id="op-1", stage="queue_wait", started_at=ts(1), duration_ms=4000),
                ev(op_id="op-1", stage="lenovo_exec", host="lenovo", started_at=ts(5), duration_ms=3000),
            ]:
                ot.append_event(event, path=journal)
            run = subprocess.run(
                [sys.executable, str(SCRIPTS / "t-timings.py"), "summary",
                 "--journal", str(journal), "--run-id", "run-1"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            payload = json.loads(run.stdout)
            self.assertEqual(payload["schema"], ot.SCHEMA)
            self.assertEqual(payload["stages"]["queue_wait"]["measured_ms"], 4000.0)
            self.assertEqual(payload["event_count"], 3)
            events = subprocess.run(
                [sys.executable, str(SCRIPTS / "t-timings.py"), "events",
                 "--journal", str(journal), "--op-id", "op-1"],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(events.returncode, 0, events.stderr)
            self.assertEqual(len(json.loads(events.stdout)["events"]), 3)


    def test_t_gitlab_dp_glab_event_is_recorded_with_hashed_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            old_file = os.environ.get("T_OPERATION_TIMINGS_FILE")
            old_run = os.environ.get("T_OPERATION_RUN_ID")
            os.environ["T_OPERATION_TIMINGS_FILE"] = str(journal)
            os.environ["T_OPERATION_RUN_ID"] = "gl-run"
            saved_path = list(sys.path)
            try:
                sys.path[:] = [str(SCRIPTS)] + [p for p in sys.path if str(p) != str(SCRIPTS)]
                from t_gitlab.gitlab_client import GitLabClient

                def runner(argv, **kwargs):
                    return subprocess.CompletedProcess(argv, 0, stdout='{"id": 7}', stderr="")

                payload = GitLabClient(runner=runner).get(
                    "gitlab.tcsbank.ru", "/projects/42/merge_requests/7")
                self.assertEqual(payload, {"id": 7})
            finally:
                sys.path[:] = saved_path
                if old_file is None:
                    os.environ.pop("T_OPERATION_TIMINGS_FILE", None)
                else:
                    os.environ["T_OPERATION_TIMINGS_FILE"] = old_file
                if old_run is None:
                    os.environ.pop("T_OPERATION_RUN_ID", None)
                else:
                    os.environ["T_OPERATION_RUN_ID"] = old_run
            events = ot.read_events(journal)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["tool"], "t-gitlab")
            self.assertEqual(events[0]["stage"], "external_request")
            self.assertEqual(events[0]["action_type"], "t-gitlab:dp-glab:GET")
            self.assertTrue(events[0]["resource_key"].startswith("sha:"))
            self.assertNotIn("/projects/42", journal.read_text(encoding="utf-8"))


    def test_existing_cli_loggers_emit_timing_events_without_changing_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            old = os.environ.get("T_OPERATION_TIMINGS_FILE")
            os.environ["T_OPERATION_TIMINGS_FILE"] = str(journal)
            try:
                for name in list(sys.modules):
                    if name == "t_lan" or name.startswith("t_lan."):
                        sys.modules.pop(name, None)
                saved_path = list(sys.path)
                sys.path[:] = [str(SCRIPTS)] + [
                    p for p in sys.path
                    if p and Path(p).resolve() != (ROOT / "tests").resolve() and str(p) != str(SCRIPTS)
                ]
                from t_lan.logging_jsonl import log_event as lan_log
                from t_git.logging_jsonl import log_event as git_log
                from t_gitlab.logging_jsonl import log_event as gl_log
                lan_log(op_id="lan-1", command="run", target="t", status="ok", exit_code=0,
                        duration_ms=1200, job_id="b" * 32, args={"argv": []},
                        log_path=Path(tmp) / "lan.jsonl")
                git_log(op_id="git-1", command="compare", intent="compare", status="ok",
                        exit_code=0, duration_ms=800, args={}, log_path=Path(tmp) / "git.jsonl")
                gl_log(op_id="gl-1", command="overview", mode="bridge", status="error",
                       exit_code=3, duration_ms=500, error_code="timeout", args={},
                       log_path=Path(tmp) / "gl.jsonl")
            finally:
                if "saved_path" in locals():
                    sys.path[:] = saved_path
                if old is None:
                    os.environ.pop("T_OPERATION_TIMINGS_FILE", None)
                else:
                    os.environ["T_OPERATION_TIMINGS_FILE"] = old
            events = ot.read_events(journal)
            tools = {e["tool"] for e in events}
            self.assertEqual(tools, {"t-lan", "t-git", "t-gitlab"})
            by_tool = {e["tool"]: e for e in events}
            self.assertEqual(by_tool["t-lan"]["job_id"], "b" * 32)
            self.assertEqual(by_tool["t-gitlab"]["outcome"], "timeout")
            self.assertEqual(by_tool["t-git"]["stage"], "tool_call")
            summary = ot.summarize(events)
            self.assertEqual({e["tool"] for e in summary["events"]}, {"t-lan", "t-git", "t-gitlab"})


    def test_real_logger_timeout_and_resume_shape_feeds_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            old = os.environ.get("T_OPERATION_TIMINGS_FILE")
            os.environ["T_OPERATION_TIMINGS_FILE"] = str(journal)
            try:
                for name in list(sys.modules):
                    if name == "t_lan" or name.startswith("t_lan."):
                        sys.modules.pop(name, None)
                saved_path = list(sys.path)
                sys.path[:] = [str(SCRIPTS)] + [p for p in sys.path if str(p) != str(SCRIPTS)]
                from t_lan.logging_jsonl import log_event as lan_log
                log_path = Path(tmp) / "lan.jsonl"
                lan_log(op_id="op-orig", command="run", target="t", status="error", exit_code=3,
                        duration_ms=500, job_id="c" * 32, error_code="bridge_wait_timeout",
                        args={"argv": []}, log_path=log_path)
                lan_log(op_id="op-orig", command="run", target="t", status="ok", exit_code=0,
                        duration_ms=200, job_id="c" * 32, args={"argv": []},
                        log_path=log_path, resumed=True, recovered_from="op-orig")
            finally:
                sys.path[:] = saved_path
                if old is None:
                    os.environ.pop("T_OPERATION_TIMINGS_FILE", None)
                else:
                    os.environ["T_OPERATION_TIMINGS_FILE"] = old
            events = ot.read_events(journal)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["outcome"], "timeout")
            self.assertTrue(events[1]["recovered"])
            self.assertEqual(events[1]["recovered_from"], "op-orig")
            summary = ot.summarize(events, op_id="op-orig")
            self.assertEqual(summary["event_count"], 2)
            self.assertEqual(summary["recoveries"], 1)


    def test_concurrent_python_and_node_writes_do_not_lose_events(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            payload_prefix = "process.env.T_OPERATION_TIMINGS_FILE"
            py_script = (
                "import sys; sys.path.insert(0, r'%s'); import operation_timings as ot\n"
                "for i in range(25):\n"
                "    ot.append_event({'op_id': f'py-{i}', 'action_type': 'x', 'stage': 'auth',"
                " 'started_at': 1700000000 + i, 'duration_ms': 10}, path=r'%s')\n"
                % (SCRIPTS, journal)
            )
            node_script = (
                "import { recordTimingEvent } from %s;\n"
                "for (let i = 0; i < 25; i += 1) {\n"
                "  recordTimingEvent({ op_id: `js-${i}`, action_type: 'x', stage: 'auth',"
                " tool: 't-jira', host: 'lenovo', started_at: new Date(1700000000000 + i).toISOString(),"
                " duration_ms: 10 });\n"
                "}\n"
                % json.dumps((SCRIPTS / "t_jira" / "timings.mjs").as_uri())
            )
            env = dict(os.environ)
            env["T_OPERATION_TIMINGS_FILE"] = str(journal)
            p1 = subprocess.Popen([sys.executable, "-c", py_script], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p2 = subprocess.Popen([node, "--input-type=module", "-e", node_script], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out1, err1 = p1.communicate(timeout=30)
            out2, err2 = p2.communicate(timeout=30)
            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
            events = ot.read_events(journal)
            self.assertEqual(len(events), 50)
            self.assertEqual(len({e["op_id"] for e in events}), 50)


    def test_logger_subprocess_feeds_timing_journal_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.jsonl"
            env = dict(os.environ)
            env["T_OPERATION_TIMINGS_FILE"] = str(journal)
            env["T_GIT_LOG_FILE"] = str(Path(tmp) / "t-git.jsonl")
            script = (
                "import sys; sys.path.insert(0, r'%s'); "
                "from t_git.logging_jsonl import log_event; "
                "log_event(op_id='git-sub', command='help', intent='help', "
                "status='ok', exit_code=0, duration_ms=1, args={})"
                % SCRIPTS
            )
            run = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True, text=True, encoding="utf-8", timeout=30, env=env,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            events = ot.read_events(journal)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["tool"], "t-git")
            self.assertEqual(events[0]["stage"], "tool_call")
            summary = ot.summarize(events)
            self.assertEqual(summary["event_count"], 1)
            self.assertEqual(summary["stages"]["tool_call"]["event_count"], 1)
            self.assertIsNotNone(summary["elapsed_ms"])



if __name__ == "__main__":
    unittest.main()
