"""StateStore concurrency (threads & OS processes), corrupt state, and request-binding tests."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_UNKNOWN_MUTATION  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

SHA_A = "a" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class StateConcurrencyTests(unittest.TestCase):
    def test_statestore_threaded_and_multiprocess_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            store = StateStore(state_dir)

            # 1) 12 concurrent threads behind a barrier
            n_threads = 12
            barrier = threading.Barrier(n_threads)
            errors: list[BaseException] = []

            def _worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    store.upsert_operation(f"op-thr-{idx:02d}", {"command": "reply", "status": "in_progress", "idx": idx})
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(errors, [])
            saved = store.load()["operations"]
            self.assertEqual(len(saved), n_threads)

            # 2) 6 independent OS processes synchronized on a start gate file
            gate_file = Path(tmp) / "go.flag"
            proc_script = "\n".join(
                [
                    "import sys, time",
                    "from pathlib import Path",
                    "sys.path.insert(0, sys.argv[1])",
                    "from t_gitlab.state import StateStore",
                    "gate = Path(sys.argv[3])",
                    "st = StateStore(sys.argv[2])",
                    "while not gate.exists():",
                    "    time.sleep(0.01)",
                    "st.upsert_operation(sys.argv[4], {'command': 'approve', 'status': 'submitted', 'pid_tag': sys.argv[4]})",
                ]
            )
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", proc_script, str(SCRIPTS_DIR), str(state_dir), str(gate_file), f"op-proc-{i:02d}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for i in range(6)
            ]
            try:
                gate_file.write_text("go", encoding="utf-8")
                for p in procs:
                    out_s, err_s = p.communicate(timeout=15)
                    self.assertEqual(p.returncode, 0, msg=err_s + out_s)
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
                    if p.stdout:
                        p.stdout.close()
                    if p.stderr:
                        p.stderr.close()
            all_ops = store.load()["operations"]
            for i in range(6):
                self.assertIn(f"op-proc-{i:02d}", all_ops)

    def test_corrupt_state_and_local_op_id_request_binding(self) -> None:
        class _FakeLocalClient:
            def __init__(self) -> None:
                self.notes: list[dict[str, Any]] = [{"id": 1, "body": "open", "resolvable": True, "resolved": False}]

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path == "/user":
                    return {"id": 7, "username": "lenovo-bot"}
                if path.endswith("/merge_requests/15"):
                    return {"iid": 15, "web_url": MR_URL, "sha": SHA_A, "title": "T", "state": "opened", "source_branch": "f", "target_branch": "main"}
                if path.endswith("/discussions/d-1"):
                    return {"id": "d-1", "notes": self.notes}
                if path.endswith("/pipelines"):
                    return [{"id": 100, "sha": SHA_A, "status": "success"}]
                if path.endswith("/approvals"):
                    return {"approved_by": []}
                return {}

            def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                return {"items": [], "completeness": {"comprehensive": True, "truncated": False}}

            def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
                res = {"id": 99, "body": (body or {}).get("body"), "author": {"username": "lenovo-bot"}}
                self.notes.append(res)
                return res

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)
            log_file = root / "events.jsonl"
            common = ["--mode", "lenovo-local", "--state-dir", str(state_dir), "--log-file", str(log_file)]

            # 1) Corrupt state returns clean JSON error, never uncaught traceback
            (state_dir / "t-gitlab-state.json").write_text("{corrupt", encoding="utf-8")
            fc = _FakeLocalClient()
            c_corrupt, o_corrupt = _cli(["status", "--op-id", "op-bad", *common], client=fc)
            self.assertEqual(c_corrupt, EXIT_INVALID)
            self.assertEqual(o_corrupt["error"]["code"], "state_unreadable")

            c_mut_corrupt, o_mut_corrupt = _cli(
                ["reply", "--url", MR_URL, "--discussion-id", "d-1", "--body", "hi", "--op-id", "op-bad", *common],
                client=fc,
            )
            self.assertEqual(c_mut_corrupt, EXIT_INVALID)
            self.assertEqual(o_mut_corrupt["error"]["code"], "state_unreadable")

            # 2) Valid local op_id request binding across commands and changed payloads
            (state_dir / "t-gitlab-state.json").unlink()
            c_ok, _ = _cli(["reply", "--url", MR_URL, "--discussion-id", "d-1", "--body", "first", "--op-id", "op-bind-1", *common], client=fc)
            self.assertEqual(c_ok, 0)

            c_diff_cmd, o_diff_cmd = _cli(["approve", "--url", MR_URL, "--expected-sha", SHA_A, "--op-id", "op-bind-1", *common], client=fc)
            self.assertEqual(c_diff_cmd, EXIT_INVALID)
            self.assertEqual(o_diff_cmd["error"]["code"], "op_id_request_mismatch")

            c_diff_body, o_diff_body = _cli(["reply", "--url", MR_URL, "--discussion-id", "d-1", "--body", "second", "--op-id", "op-bind-1", *common], client=fc)
            self.assertEqual(c_diff_body, EXIT_INVALID)
            self.assertEqual(o_diff_body["error"]["code"], "op_id_request_mismatch")

            c_read1, _ = _cli(["overview", "--url", MR_URL, "--op-id", "op-read-1", *common], client=fc)
            self.assertEqual(c_read1, 0)
            c_read2, o_read2 = _cli(["diff", "--url", MR_URL, "--op-id", "op-read-1", *common], client=fc)
            self.assertEqual(c_read2, EXIT_INVALID)
            self.assertEqual(o_read2["error"]["code"], "op_id_request_mismatch")

            # Failed resume preserves saved command and terminal status
            store = StateStore(state_dir)
            store.upsert_operation(
                "op-term-fail",
                {"command": "close-mr", "mode": "lenovo-local", "params": {"url": MR_URL}, "status": "failed", "terminal_outcome": "worker_timeout"},
            )
            c_res, o_res = _cli(["resume", "--op-id", "op-term-fail", *common], client=fc)
            self.assertEqual(c_res, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(o_res["applied"], False)
            rec_after = store.get_operation("op-term-fail") or {}
            self.assertEqual(rec_after.get("command"), "close-mr")
            self.assertEqual(rec_after.get("status"), "failed")


if __name__ == "__main__":
    unittest.main()
