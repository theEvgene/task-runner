"""Regression tests for operate-1..6: fail-closed baselines, identity persistence, compare timeouts, and bridge pending reconcile."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (SCRIPTS_DIR, SCRIPTS_DIR / "lan_bridge"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import lan_bridge as bridge  # noqa: E402
from bridge_target_fixtures import parser_double  # noqa: E402
from t_gitlab.bridge_stage import bridge_wait  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.core_ci import prewrite_snapshot_job_retry, reconcile_job_retry, retry_job  # noqa: E402
from t_gitlab.core_mr import append_image  # noqa: E402
from t_gitlab.core_rebase import rebase_mr  # noqa: E402
from t_gitlab.core_reconcile import reconcile_mutation_readback  # noqa: E402
from t_gitlab.core_write import reply_discussion  # noqa: E402
from t_gitlab.models import EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/22"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, json.loads(buf.getvalue().strip())


class ThreeAxisOperateTests(unittest.TestCase):
    def test_operate_1_2_3_4_6_fail_closed_baselines_identities_and_compare_timeout(self) -> None:
        class _ReconcileClient:
            def __init__(self) -> None:
                self.disc_notes = [
                    {"id": 10, "body": "agree  more", "author": {"username": "alice"}},
                    {"id": 11, "body": "agree more", "author": {"username": "bob"}},
                ]

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path.endswith("/discussions/d-1"):
                    return {"id": "d-1", "notes": self.disc_notes}
                if path.endswith("/merge_requests/22"):
                    return {"iid": 22, "web_url": MR_URL, "sha": SHA_A, "description": "intro\n![pic](/uploads/99/other.png)", "diff_refs": {"base_sha": SHA_B, "start_sha": SHA_B, "head_sha": SHA_A}}
                if "/discussions" in path:
                    return [{"id": "d-inline", "notes": [
                        {"id": 21, "body": "fix", "author": {"username": "alice"}, "position": {"new_path": "f.py", "old_path": "f.py", "new_line": 5, "head_sha": SHA_A}},
                        {"id": 22, "body": "fix", "author": {"username": "alice"}, "position": {"new_path": "f.py", "old_path": "f.py", "new_line": 5, "head_sha": SHA_A}},
                    ]}]
                if path.endswith("/user"):
                    return {"username": "alice"}
                return {}

            def post(self, host: str, path: str, data: Any = None, **kwargs: Any) -> Any:
                return {"id": 15} if path.endswith("/notes") else {}

            def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                return {"items": self.get(host, path, **kwargs), "completeness": {"comprehensive": True, "truncated": False}}

        rc = _ReconcileClient()
        # operate-1 & operate-6: missing baseline / whitespace mismatch / ambiguous inline candidates fail closed
        r_nb, c_nb = reconcile_mutation_readback(rc, {"command": "reply", "params": {"url": MR_URL, "discussion_id": "d-1", "body": "agree more"}, "pre_write": {}})
        self.assertEqual(c_nb, EXIT_UNKNOWN_MUTATION)
        self.assertIsNone(r_nb["applied"])

        r_ws, c_ws = reconcile_mutation_readback(rc, {"command": "reply", "params": {"url": MR_URL, "discussion_id": "d-1", "body": "agree more"}, "pre_write": {"baseline_complete": True, "actor": "alice", "existing_note_ids": []}})
        self.assertEqual(c_ws, EXIT_UNKNOWN_MUTATION)
        self.assertIsNone(r_ws["applied"])
        self.assertEqual(r_ws["error"]["code"], "reply_reconcile_baseline_incomplete")

        r_amb, c_amb = reconcile_mutation_readback(rc, {"command": "comment-line", "params": {"url": MR_URL, "path": "f.py", "new_line": 5, "expected_sha": SHA_A, "body": "fix"}, "pre_write": {"baseline_complete": True, "actor": "alice", "head_sha": SHA_A, "existing_note_ids": [], "position": {"new_path": "f.py", "old_path": "f.py", "new_line": 5, "head_sha": SHA_A}}})
        self.assertEqual(c_amb, EXIT_UNKNOWN_MUTATION)
        self.assertIn("ambiguous", r_amb["error"]["code"])

        # direct reply rejects omitted readback author
        original_post = rc.post
        def post_direct(*args: Any, **kwargs: Any) -> Any:
            rc.disc_notes.append({"id": 15, "body": "direct", "author": {}})
            return original_post(*args, **kwargs)
        rc.post = post_direct
        with self.assertRaises(TGitlabError) as ctx_auth:
            reply_discussion(rc, mr_url=MR_URL, discussion_id="d-1", body="direct")
        self.assertEqual(ctx_auth.exception.code, "readback_actor_mismatch")

        # operate-2: append-image fails closed without uploaded identity or matching URL, and persists upload pre-PUT
        r_noid, c_noid = reconcile_mutation_readback(rc, {"command": "append-image", "params": {"url": MR_URL, "alt": "pic"}, "pre_write": {"pre_description": "intro"}})
        self.assertEqual(c_noid, EXIT_UNKNOWN_MUTATION)
        self.assertIsNone(r_noid["applied"])

        r_wu, c_wu = reconcile_mutation_readback(rc, {"command": "append-image", "params": {"url": MR_URL, "alt": "pic"}, "pre_write": {"pre_description": "intro", "uploaded_markdown": "![pic](/uploads/77/mine.png)", "upload_url": "/uploads/77/mine.png"}})
        self.assertEqual(c_wu, EXIT_UNKNOWN_MUTATION)
        self.assertIsNone(r_wu["applied"])
        self.assertEqual(r_wu["error"]["code"], "append_image_unrelated_change")

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "shot.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
            seen_uploads: list[dict[str, Any]] = []

            class _UpClient:
                def upload_file(self, host: str, proj: str, p: Path) -> dict[str, Any]:
                    return {"url": "/uploads/12/shot.png", "markdown": "![shot](/uploads/12/shot.png)", "alt": "shot"}

                def get(self, host: str, path: str, **kwargs: Any) -> Any:
                    return {"description": "pre"} if not seen_uploads else {"description": "pre\n\n![shot](/uploads/12/shot.png)"}

                def put(self, host: str, path: str, body: dict[str, Any]) -> Any:
                    self.put_saw_persisted_upload = bool(seen_uploads)
                    return {}

            uc = _UpClient()
            res_u, code_u = append_image(uc, mr_url=MR_URL, image_file=str(img), on_uploaded=seen_uploads.append)
            self.assertEqual(code_u, 0)
            self.assertTrue(getattr(uc, "put_saw_persisted_upload", False))
            self.assertTrue(res_u["verified"])

        # operate-3: job-retry fails closed without baseline + invokes on_submitted before readback
        class _RetryClient:
            def __init__(self) -> None:
                self.retried = False

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path.endswith("/jobs/50"):
                    return {"id": 50, "name": "test", "status": "failed", "pipeline": {"id": 5}, "commit": {"id": SHA_A}}
                if path.endswith("/jobs/55"):
                    return {"id": 55, "name": "test", "status": "running", "pipeline": {"id": 5}, "commit": {"id": SHA_A}}
                if path.endswith("/merge_requests/22"):
                    return {"iid": 22, "sha": SHA_A}
                if path.endswith("/pipelines/5"):
                    return {"id": 5, "sha": SHA_A}
                return {}

            def post(self, host: str, path: str, data: Any = None, **kwargs: Any) -> Any:
                self.retried = True
                return {"id": 55}

            def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                if "/pipelines/5/jobs" in path:
                    items = [{"id": 50, "name": "test"}] + ([{"id": 55, "name": "test"}] if self.retried else [])
                    return {"items": items, "completeness": {"comprehensive": True, "truncated": False}}
                return {"items": [{"id": 5, "sha": SHA_A}], "completeness": {"comprehensive": True, "truncated": False}}

        r_c = _RetryClient()
        snap = prewrite_snapshot_job_retry(r_c, job_id=50, mr_url=MR_URL)
        self.assertTrue(snap["baseline_complete"])
        r_no_base, c_rnb = reconcile_job_retry(r_c, {"op_id": "jr-1", "params": {"url": MR_URL, "job_id": 50}, "pre_write": {"baseline_complete": False}})
        self.assertEqual(c_rnb, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(r_no_base["error"]["code"], "retry_reconcile_baseline_incomplete")

        submitted_ids: list[int] = []
        _, c_rt = retry_job(r_c, job_id=50, mr_url=MR_URL, on_submitted=submitted_ids.append)
        self.assertEqual(c_rt, 0)
        self.assertEqual(submitted_ids, [55])

        # operate-4: compare_timeout / overflow raises ancestry_unverifiable (exit 5)
        class _RebaseCompareTimeoutClient:
            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path.endswith("/merge_requests/22") or "/merge_requests/22?" in path:
                    return {"iid": 22, "web_url": MR_URL, "state": "opened", "source_branch": "f", "target_branch": "main", "sha": SHA_B, "rebase_in_progress": False, "merge_error": None}
                if "/repository/branches/main" in path:
                    return {"commit": {"id": SHA_C}}
                if "/repository/merge_base" in path:
                    raise TGitlabError("gitlab_not_found", "404", exit_code=1)
                if "/repository/compare" in path:
                    return {"compare_timeout": True, "commits": []}
                return {}

            def put(self, host: str, path: str, data: Any = None, **kwargs: Any) -> Any:
                return {"rebase_in_progress": True}

        with mock.patch("time.sleep", return_value=None):
            with self.assertRaises(TGitlabError) as ctx_reb:
                rebase_mr(_RebaseCompareTimeoutClient(), mr_url=MR_URL, expected_sha=SHA_B, pre_write={"source_branch": "f", "target_branch": "main", "pre_head_sha": SHA_B, "target_tip_sha": SHA_C})
            self.assertEqual(ctx_reb.exception.exit_code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(ctx_reb.exception.code, "ancestry_unverifiable")

    def test_operate_5_pending_reconcile_job_timeout_resume_finished_refused_and_resubmit(self) -> None:
        with parser_double(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q, key_file, shared, state_dir = root / "q", root / "k.bin", root / "sh", root / "st"
            q.mkdir()
            shared.mkdir()
            key = b"0123456789abcdef0123456789abcdef"
            key_file.write_bytes(key)
            cfg = root / "cfg.json"
            cfg.write_text(json.dumps({
                "schema": "task-runner/lan-bridge-config/1", "queue_dir": str(q), "key_file": str(key_file),
                "key_format": "raw", "lenovo_python": r"C:\fixture\python.exe", "lenovo_checkout": r"C:\fixture\task-runner",
                "shared_dell_dir": str(shared), "shared_lenovo_dir": str(shared), "wait_seconds": 0.05, "poll_seconds": 0.01,
            }), encoding="utf-8")
            store = StateStore(state_dir)
            common = ["--config", str(cfg), "--state-dir", str(state_dir), "--log-file", str(root / "l.jsonl")]

            def _seed_pending(op_id: str, fname: str, rec_jid: str) -> Path:
                sf = shared / fname
                sf.write_text('{"cmd":"resolve"}', encoding="utf-8")
                store.upsert_operation(op_id, {
                    "command": "resolve", "mode": "bridge", "status": "unknown",
                    "params": {"url": MR_URL, "discussion_id": "d1", "resolved": True},
                    "job_id": "a" * 32, "reconcile_job_id": rec_jid, "reconcile_staged_files": [str(sf)],
                })
                bridge.publish(str(q / "jobs"), rec_jid, bridge.seal(bridge.build_job_payload(job_id=rec_jid, command="echo rec", working_directory=r"C:\fixture\task-runner"), key))
                return sf

            # Branch 1 + 2: waiting timeout preserves staged file + ID; second resume polls same ID & cleans on complete
            rec1 = "1" * 32
            sf1 = _seed_pending("op-rec-wait", "r1.json", rec1)
            jobs_before = len(list((q / "jobs").glob("*.json")))
            with mock.patch.object(bridge_wait, "job_status", return_value={"outcome": "waiting", "proof": {"job": "present"}}):
                c1, o1 = _cli(["resume", "--op-id", "op-rec-wait", *common])
            self.assertEqual(c1, 3)
            self.assertEqual(o1["error"]["code"], "bridge_reconcile_timeout")
            self.assertTrue(sf1.exists())
            self.assertEqual((store.get_operation("op-rec-wait") or {}).get("reconcile_job_id"), rec1)
            self.assertEqual(len(list((q / "jobs").glob("*.json"))), jobs_before)

            bridge.publish(str(q / "results"), rec1, bridge.seal(bridge.build_result_payload(job_id=rec1, status="completed", exit_code=0, stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "resolve", "verified": True})), key))
            c2, o2 = _cli(["resume", "--op-id", "op-rec-wait", *common])
            self.assertEqual(c2, 0)
            self.assertTrue(o2["resumed"])
            self.assertFalse(sf1.exists())
            self.assertIsNone((store.get_operation("op-rec-wait") or {}).get("reconcile_job_id"))
            self.assertEqual(len(list((q / "jobs").glob("*.json"))), jobs_before)

            # Branch 3: FetchTimeout with FINISHED + peek_result recovers cleanly
            rec3 = "3" * 32
            sf3 = _seed_pending("op-rec-fin", "r3.json", rec3)
            fin_payload = bridge.build_result_payload(job_id=rec3, status="completed", exit_code=0, stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "resolve", "verified": True}))
            with mock.patch.object(bridge, "fetch_result", side_effect=bridge.FetchTimeout("late")), \
                 mock.patch.object(bridge_wait, "job_status", return_value={"outcome": bridge_wait.FINISHED}), \
                 mock.patch.object(bridge_wait, "peek_result", return_value=fin_payload):
                c3, o3 = _cli(["resume", "--op-id", "op-rec-fin", *common])
            self.assertEqual(c3, 0)
            self.assertTrue(o3["verified"])
            self.assertFalse(sf3.exists())

            # Branch 4: REFUSED cleans staged file, clears reconcile_job_id, exits 2
            rec4 = "4" * 32
            sf4 = _seed_pending("op-rec-ref", "r4.json", rec4)
            with mock.patch.object(bridge, "fetch_result", side_effect=bridge.FetchTimeout("t")), \
                 mock.patch.object(bridge_wait, "job_status", return_value={"outcome": bridge_wait.REFUSED}):
                c4, o4 = _cli(["resume", "--op-id", "op-rec-ref", *common])
            self.assertEqual(c4, 2)
            self.assertEqual(o4["error"]["code"], "bridge_job_refused")
            self.assertFalse(sf4.exists())
            self.assertIsNone((store.get_operation("op-rec-ref") or {}).get("reconcile_job_id"))

            # Branch 5: terminal failure on old reconcile job cleans old staged file and dispatches 1 fresh job
            rec5 = "5" * 32
            sf5 = _seed_pending("op-rec-resub", "r5.json", rec5)
            bridge.publish(str(q / "results"), rec5, bridge.seal(bridge.build_result_payload(job_id=rec5, status="failed", exit_code=-1, timed_out=True, stdout="", stderr="oom"), key))
            orig_fetch = bridge.fetch_result

            def _complete_new_rec(qdir: str, k: bytes, jid: str, **kw: Any) -> dict[str, Any]:
                if jid != rec5:
                    bridge.publish(str(Path(qdir) / "results"), jid, bridge.seal(bridge.build_result_payload(job_id=jid, status="completed", exit_code=0, stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "resolve", "verified": True})), k))
                return orig_fetch(qdir, k, jid, **kw)

            with mock.patch.object(bridge, "fetch_result", side_effect=_complete_new_rec):
                c5, o5 = _cli(["resume", "--op-id", "op-rec-resub", *common])
            self.assertEqual(c5, 0)
            self.assertNotEqual(o5["reconcile_job_id"], rec5)
            self.assertFalse(sf5.exists())


if __name__ == "__main__":
    unittest.main()
