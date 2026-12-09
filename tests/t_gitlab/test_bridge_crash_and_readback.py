"""Bridge concurrency, crash-window, and direct create-mr/comment-line readback tests."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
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
from t_gitlab.bridge_runner import execute_via_bridge, load_bridge_config  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.core_mr import create_mr  # noqa: E402
from t_gitlab.core_write import comment_line  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore, compute_op_request_digest  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class BridgeCrashAndReadbackTests(unittest.TestCase):
    def _bridge_env(self, root: Path) -> tuple[Path, Path, Path, Path]:
        q = root / "queue"
        q.mkdir(parents=True, exist_ok=True)
        key_file = root / "secret.key"
        key_file.write_bytes(b"0123456789abcdef0123456789abcdef")
        cfg_path = root / "lan-bridge.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "schema": "task-runner/lan-bridge-config/1",
                    "queue_dir": str(q),
                    "key_file": str(key_file),
                    "key_format": "raw",
                    "lenovo_python": r"C:\fixture\python.exe",
                    "lenovo_checkout": r"C:\fixture\task-runner",
                    "wait_seconds": 5.0,
                    "poll_seconds": 0.02,
                }
            ),
            encoding="utf-8",
        )
        return q, key_file, cfg_path, root / "state"

    def test_concurrent_same_op_bridge_and_crash_windows(self) -> None:
        with parser_double(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q, _kf, cfg_path, state_dir = self._bridge_env(root)
            cfg = load_bridge_config(config_path=cfg_path)
            store = StateStore(state_dir)
            common = ["--config", str(cfg_path), "--state-dir", str(state_dir), "--log-file", str(root / "l.jsonl")]

            # 1) Concurrent same-op_id execute_via_bridge behind barrier publishes exactly 1 job
            orig_fetch = bridge.fetch_result
            publish_lock = threading.Lock()
            published_jids: list[str] = []

            def _auto_complete_fetch(qdir: str, k: bytes, jid: str, **kwargs: Any) -> dict[str, Any]:
                with publish_lock:
                    published_jids.append(jid)
                    res_path = Path(qdir) / "results" / f"{jid}.json"
                    if not res_path.is_file():
                        bridge.publish(
                            str(Path(qdir) / "results"),
                            jid,
                            bridge.seal(
                                bridge.build_result_payload(
                                    job_id=jid,
                                    status="completed",
                                    exit_code=0,
                                    stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "approve", "verified": True}),
                                ),
                                k,
                            ),
                        )
                return orig_fetch(qdir, k, jid, **kwargs)

            barrier = threading.Barrier(4)
            results: list[tuple[dict[str, Any], int]] = []
            errs: list[BaseException] = []

            def _conc_submit() -> None:
                try:
                    barrier.wait(timeout=5)
                    res = execute_via_bridge(
                        command="approve",
                        params={"url": MR_URL, "expected_sha": SHA_A},
                        cfg=cfg,
                        store=store,
                        op_id="op-same-conc",
                    )
                    results.append(res)
                except BaseException as exc:  # pragma: no cover
                    errs.append(exc)

            bridge.fetch_result = _auto_complete_fetch
            try:
                thrs = [threading.Thread(target=_conc_submit) for _ in range(4)]
                for t in thrs:
                    t.start()
                for t in thrs:
                    t.join(timeout=10)
            finally:
                bridge.fetch_result = orig_fetch

            self.assertEqual(errs, [])
            self.assertEqual(len(results), 4)
            self.assertTrue(all(code == 0 for _, code in results))
            self.assertEqual(len(list((q / "jobs").glob("*.json"))), 1)
            self.assertEqual(len(set(published_jids)), 1)

            # 2a) Crash after durable reservation before publish -> reuses exact job_id, 1 job total
            q2, _k2, cfg2_path, state2 = self._bridge_env(root / "c2")
            cfg2 = load_bridge_config(config_path=cfg2_path)
            store2 = StateStore(state2)
            reserved_jid = "a" * 32
            params_resolve = {"url": MR_URL, "discussion_id": "d-1", "resolved": True}
            store2.upsert_operation(
                "op-prepub",
                {
                    "command": "resolve",
                    "mode": "bridge",
                    "params": params_resolve,
                    "request_digest": compute_op_request_digest("resolve", params_resolve),
                    "job_id": reserved_jid,
                    "status": "submitting",
                },
            )
            bridge.fetch_result = _auto_complete_fetch
            try:
                res_a, code_a = execute_via_bridge(command="resolve", params=params_resolve, cfg=cfg2, store=store2, op_id="op-prepub")
            finally:
                bridge.fetch_result = orig_fetch
            self.assertEqual(code_a, 0)
            self.assertEqual(res_a["ok"], True)
            self.assertEqual([p.name for p in (q2 / "jobs").glob("*.json")], [f"{reserved_jid}.json"])

            # 2b) Crash after publish before "submitted" upsert -> adopts published job_id, no 2nd job, pending resume waits
            q3, k3_file, cfg3_path, state3 = self._bridge_env(root / "c3")
            key3 = k3_file.read_bytes()
            cfg3 = load_bridge_config(config_path=cfg3_path)
            store3 = StateStore(state3)
            pub_jid = "b" * 32
            bridge.publish(
                str(q3 / "jobs"),
                pub_jid,
                bridge.seal(bridge.build_job_payload(job_id=pub_jid, command="echo pending", working_directory=r"C:\fixture\task-runner"), key3),
            )
            store3.upsert_operation(
                "op-postpub",
                {
                    "command": "resolve",
                    "mode": "bridge",
                    "params": params_resolve,
                    "request_digest": compute_op_request_digest("resolve", params_resolve),
                    "job_id": pub_jid,
                    "status": "submitting",
                },
            )
            c_pend, o_pend = _cli(
                ["resume", "--op-id", "op-postpub", "--wait", "0.08", "--poll", "0.02", "--config", str(cfg3_path), "--state-dir", str(state3), "--log-file", str(root / "l3.jsonl")]
            )
            self.assertEqual(c_pend, EXIT_UNKNOWN)
            self.assertEqual(o_pend["error"]["code"], "bridge_fetch_timeout")
            self.assertEqual(len(list((q3 / "jobs").glob("*.json"))), 1)

            bridge.publish(
                str(q3 / "results"),
                pub_jid,
                bridge.seal(
                    bridge.build_result_payload(
                        job_id=pub_jid,
                        status="completed",
                        exit_code=0,
                        stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "resolve", "verified": True}),
                    ),
                    key3,
                ),
            )
            _res_b, code_b = execute_via_bridge(command="resolve", params=params_resolve, cfg=cfg3, store=store3, op_id="op-postpub")
            self.assertEqual(code_b, 0)
            self.assertEqual(len(list((q3 / "jobs").glob("*.json"))), 1)

            # 2c) Legacy submitting-without-job_id record: execute_via_bridge refuses; resume readback absence stays unknown
            store.upsert_operation(
                "op-legacy-sub",
                {
                    "command": "reply",
                    "mode": "bridge",
                    "params": {"url": MR_URL, "discussion_id": "d-1", "body": "legacy", "allow_resolved": False},
                    "pre_write": {"existing_note_ids": [1]},
                    "status": "submitting",
                    "job_id": None,
                },
            )
            with self.assertRaises(TGitlabError) as ctx_legacy:
                execute_via_bridge(
                    command="reply",
                    params={"url": MR_URL, "discussion_id": "d-1", "body": "legacy", "allow_resolved": False},
                    cfg=cfg,
                    store=store,
                    op_id="op-legacy-sub",
                )
            self.assertEqual(ctx_legacy.exception.code, "op_id_unknown_in_flight")

            class _AbsentClient:
                def get(self, host: str, path: str, **kwargs: Any) -> Any:
                    if path == "/user":
                        return {"username": "lenovo-bot"}
                    if path.endswith("/discussions/d-1"):
                        return {"id": "d-1", "notes": [{"id": 1, "body": "open"}]}
                    return {}

                def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                    return {"items": [], "completeness": {"comprehensive": True, "truncated": False}}

            c_unk, o_unk = _cli(["resume", "--op-id", "op-legacy-sub", *common], client=_AbsentClient())
            self.assertEqual(c_unk, EXIT_UNKNOWN_MUTATION)
            self.assertIsNone(o_unk["applied"])
            self.assertEqual(o_unk["status"], "unknown")
            self.assertEqual(o_unk["error"]["code"], "mutation_outcome_unknown")
            self.assertEqual(o_unk["next_actions"][0]["kind"], "resume")
            self.assertNotIn("Safe to invoke a fresh", json.dumps(o_unk))

    def test_direct_create_mr_and_inline_comment_readback_verification(self) -> None:
        class _BadCreateClient:
            def __init__(self, *, rb_sha: str = SHA_A, rb_src: str = "feat/x", rb_tgt: str = "main") -> None:
                self.rb_sha, self.rb_src, self.rb_tgt = rb_sha, rb_src, rb_tgt

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if "/repository/branches/" in path:
                    return {"name": "feat/x", "commit": {"id": SHA_A}}
                if "/merge_requests?" in path:
                    return []
                if path.endswith("/merge_requests/44"):
                    return {
                        "iid": 44, "web_url": MR_URL, "state": "opened", "draft": False, "title": "Feat X",
                        "source_branch": self.rb_src, "target_branch": self.rb_tgt, "sha": self.rb_sha,
                        "squash": True, "force_remove_source_branch": True,
                    }
                return {"default_branch": "main"}

            def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
                return {"iid": 44}

        for bad_create in ({"rb_sha": SHA_B}, {"rb_tgt": "develop"}, {"rb_src": "other"}):
            with self.assertRaises(TGitlabError) as ctx_cm:
                create_mr(_BadCreateClient(**bad_create), host="gitlab.corp.internal", project="org/svc", source_branch="feat/x", expected_sha=SHA_A, title="Feat X")
            self.assertEqual(ctx_cm.exception.code, "create_mr_readback_mismatch")

        class _InlineClient:
            def __init__(self, *, user_obj: Any, rb_author: str, rb_body: str, rb_sha: str) -> None:
                self.user_obj, self.rb_author, self.rb_body, self.rb_sha = user_obj, rb_author, rb_body, rb_sha

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path == "/user":
                    return self.user_obj
                if path.endswith("/merge_requests/15"):
                    return {"iid": 15, "web_url": MR_URL, "sha": SHA_A, "diff_refs": {"base_sha": SHA_B, "start_sha": SHA_B, "head_sha": SHA_A}}
                if path.endswith("/discussions/d-in"):
                    return {
                        "id": "d-in",
                        "notes": [{
                            "id": 701, "author": {"username": self.rb_author}, "body": self.rb_body,
                            "position": {"new_path": "src/a.py", "new_line": 2, "head_sha": self.rb_sha},
                        }],
                    }
                return {}

            def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                return {"items": [{"old_path": "src/a.py", "new_path": "src/a.py", "diff": "@@ -1,1 +1,2 @@\n line1\n+line2\n"}], "completeness": {"comprehensive": True, "truncated": False}}

            def post(self, host: str, path: str, body: dict[str, Any] | None = None) -> Any:
                return {"id": "d-in", "notes": [{"id": 701}]}

        for bad_kwargs, expected_code in (
            ({"user_obj": {}, "rb_author": "bot", "rb_body": "ok", "rb_sha": SHA_A}, "gitlab_user_unconfirmed"),
            ({"user_obj": {"username": "bot"}, "rb_author": "other", "rb_body": "ok", "rb_sha": SHA_A}, "readback_actor_mismatch"),
            ({"user_obj": {"username": "bot"}, "rb_author": "bot", "rb_body": "tampered", "rb_sha": SHA_A}, "readback_body_mismatch"),
            ({"user_obj": {"username": "bot"}, "rb_author": "bot", "rb_body": "ok", "rb_sha": SHA_C}, "readback_sha_mismatch"),
        ):
            with self.assertRaises(TGitlabError) as ctx_in:
                comment_line(_InlineClient(**bad_kwargs), mr_url=MR_URL, path="src/a.py", new_line=2, expected_sha=SHA_A, body="ok")
            self.assertEqual(ctx_in.exception.code, expected_code)


if __name__ == "__main__":
    unittest.main()
