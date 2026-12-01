"""AC1 & AC2 tests: ready inline_positions, bridge staging/reconcile, diff pinning, and server limits."""

from __future__ import annotations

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
from t_gitlab.bridge_runner import execute_via_bridge, load_bridge_config  # noqa: E402
from t_gitlab.chunks import _chunk_items  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.core_write import comment_line  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import EXIT_BLOCKED, EXIT_INCOMPLETE, EXIT_INVALID, EXIT_UNKNOWN_MUTATION  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
BASE_SHA = "0" * 40
START_SHA = "1" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"
OTHER_MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/99"


class RealisticDiffAndInlineAPI:
    def __init__(self) -> None:
        self.head_sha = SHA_A
        self.base_sha = BASE_SHA
        self.start_sha = START_SHA
        self.mr_get_count = 0
        self.drift_after_diffs_to: str | None = None
        self.versions: Any = [{"id": 7, "state": "collected", "head_commit_sha": SHA_A, "base_commit_sha": BASE_SHA, "start_commit_sha": START_SHA, "overflow": False, "without_files": False}]
        self.versions_rc = 0
        self.diffs: list[dict[str, Any]] = [
            {
                "old_path": "src/old_name.py",
                "new_path": "src/new_name.py",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": True,
                "collapsed": False,
                "too_large": False,
                "diff": "@@ -4,3 +4,3 @@\n ctx4\n-old5\n+add5\n ctx6\n",
            }
        ]
        self.post_count = 0
        self.drop_next_post = False
        self.discussions: list[dict[str, Any]] = []
        self.next_id = 800

    def __call__(self, argv: list[str], *, input=None, **kwargs) -> subprocess.CompletedProcess:
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        body = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8")) if "--input" in argv else {}

        if path == "/user":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 9, "username": "reviewer-dev"}), stderr="")
        if path.endswith("/merge_requests/15") and method == "GET":
            self.mr_get_count += 1
            sha = self.drift_after_diffs_to if (self.drift_after_diffs_to and self.mr_get_count >= 2) else self.head_sha
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "iid": 15,
                        "web_url": MR_URL,
                        "state": "opened",
                        "sha": sha,
                        "diff_refs": {"base_sha": self.base_sha, "start_sha": self.start_sha, "head_sha": sha},
                    }
                ),
                stderr="",
            )
        if "/versions?" in path:
            if self.versions_rc != 0:
                return subprocess.CompletedProcess(argv, self.versions_rc, stdout="", stderr="HTTP 500 server error")
            rows = self.versions if "&page=1" in path else []
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
        if "/diffs?" in path:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.diffs if "&page=1" in path else []), stderr="")
        if "/discussions?" in path and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.discussions if "&page=1" in path else []), stderr="")
        if path.endswith("/discussions") and method == "POST":
            self.post_count += 1
            self.next_id += 1
            disc = {
                "id": f"d-{self.next_id}",
                "notes": [{"id": self.next_id, "author": {"username": "reviewer-dev"}, "body": body["body"], "position": body["position"]}],
            }
            self.discussions.append(disc)
            if self.drop_next_post:
                self.drop_next_post = False
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="connection dropped")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(disc), stderr="")
        if "/discussions/d-" in path and method == "GET":
            did = path.rsplit("/", 1)[-1]
            found = next((d for d in self.discussions if d["id"] == did), {})
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 {method} {path}")


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class FollowupInlineDiffTests(unittest.TestCase):
    def test_inline_readback_and_resume_require_full_position(self) -> None:
        class MissingPositionAPI(RealisticDiffAndInlineAPI):
            def __call__(self, argv, **kwargs):
                result = super().__call__(argv, **kwargs)
                if '/discussions/d-' in argv[-1] and argv[argv.index('--method') + 1] == 'GET':
                    data = json.loads(result.stdout)
                    for key in ('base_sha', 'start_sha', 'old_path', 'old_line'):
                        data['notes'][0]['position'].pop(key, None)
                    result.stdout = json.dumps(data)
                return result

        with tempfile.TemporaryDirectory() as tmp:
            common = ['--state-dir', tmp, '--log-file', str(Path(tmp) / 'log'), '--mode', 'lenovo-local']
            args = ['comment-line', '--url', MR_URL, '--path', 'src/new_name.py', '--new-line', '4', '--expected-sha', SHA_A, '--body', 'hello']
            api = MissingPositionAPI()
            code, result = _cli([*args, '--op-id', 'direct', *common], GitLabClient(runner=api))
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, result)
            self.assertEqual(api.post_count, 1)

            api = RealisticDiffAndInlineAPI()
            api.drop_next_post = True
            client = GitLabClient(runner=api)
            code, result = _cli([*args, '--op-id', 'resume', *common], client)
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, result)
            pos = api.discussions[0]['notes'][0]['position']
            pos.update(old_path='unrelated/renamed.py', old_line=214)
            code, result = _cli(['resume', '--op-id', 'resume', *common], client)
            self.assertNotEqual(code, 0, result)
            self.assertEqual(result['error']['code'], 'comment_line_reconcile_unproven')
            self.assertNotIn('Safe to invoke', json.dumps(result))
            pos.pop('old_path')
            pos.pop('old_line')
            code, result = _cli(['resume', '--op-id', 'resume', *common], client)
            self.assertNotEqual(code, 0, result)
            self.assertEqual(result['error']['code'], 'comment_line_reconcile_unproven')
            self.assertEqual(api.post_count, 1)

    def test_ac1_ready_positions_validation_strictness_op_binding_and_bridge_reconcile(self) -> None:
        api = RealisticDiffAndInlineAPI()
        client = GitLabClient(runner=api)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "s"), "--chunk-dir", str(root / "c"), "--log-file", str(root / "l.jsonl")]

            c_diff, o_diff = _cli(["diff", "--url", MR_URL, *common], client)
            self.assertEqual(c_diff, 0)
            self.assertEqual(o_diff["summary"]["inline_positions_count"], 3)
            self.assertIsNotNone(o_diff["first_inline_position"])
            c_chk, o_chk = _cli(["read-chunk", "--handle", o_diff["chunks"]["handle"], "--chunk", "1", *common], client)
            self.assertEqual(c_chk, 0)
            positions = o_chk["data"][0]["inline_positions"]
            self.assertEqual([p["new_line"] for p in positions], [4, 5, 6])
            self.assertEqual(positions[0]["old_line"], 4)  # context
            self.assertNotIn("old_line", positions[1])     # added '+'
            self.assertEqual(positions[0]["old_path"], "src/old_name.py")
            self.assertEqual(positions[0]["new_path"], "src/new_name.py")

            pos_file = root / "pos_add.json"
            pos_file.write_text(json.dumps(positions[1]), encoding="utf-8")

            # Offline validate & conflict/cross-MR checks
            c_val, o_val = _cli(["validate", "--target-command", "comment-line", "--url", MR_URL, "--position-file", str(pos_file), "--body", "Check", *common])
            self.assertEqual(c_val, 0)
            self.assertEqual(o_val["validated_params"]["position"]["new_line"], 5)

            c_mix, o_mix = _cli(["comment-line", "--url", MR_URL, "--position-file", str(pos_file), "--path", "src/new_name.py", "--body", "x", *common], client)
            self.assertEqual(c_mix, EXIT_INVALID)
            self.assertEqual(o_mix["error"]["code"], "conflicting_position_options")

            c_mr, o_mr = _cli(["comment-line", "--url", OTHER_MR_URL, "--position-file", str(pos_file), "--body", "x", *common], client)
            self.assertEqual(c_mr, EXIT_INVALID)
            self.assertEqual(o_mr["error"]["code"], "position_mr_mismatch")

            # Ambiguous old_line on added '+' line rejected; context missing old_line rejected
            bad_add = {**positions[1], "old_line": 5}
            c_ba, o_ba = _cli(["comment-line", "--url", MR_URL, "--position", json.dumps(bad_add), "--body", "Amb", *common], client)
            self.assertEqual(c_ba, EXIT_BLOCKED)
            self.assertEqual(o_ba["error"]["code"], "invalid_diff_position")

            bad_ctx = {k: v for k, v in positions[0].items() if k != "old_line"}
            c_bc, o_bc = _cli(["comment-line", "--url", MR_URL, "--position", json.dumps(bad_ctx), "--body", "Ctx", *common], client)
            self.assertEqual(c_bc, EXIT_BLOCKED)
            self.assertEqual(o_bc["error"]["code"], "invalid_diff_position")

            # Stale base_sha / head_sha returns both revisions and diff action
            stale_pos = {**positions[1], "head_sha": SHA_B}
            c_st, o_st = _cli(["comment-line", "--url", MR_URL, "--position", json.dumps(stale_pos), "--body", "Stale", *common], client)
            self.assertEqual(c_st, EXIT_BLOCKED)
            self.assertEqual(o_st["error"]["code"], "sha_mismatch")
            self.assertEqual(o_st["error"]["details"]["expected_sha"], SHA_B)
            self.assertEqual(o_st["error"]["details"]["observed_sha"], SHA_A)
            self.assertEqual(o_st["next_actions"][0]["kind"], "diff")

            # Direct ready position publish works and binds op-id to exact position
            c_ok, o_ok = _cli(["comment-line", "--url", MR_URL, "--position-file", str(pos_file), "--body", "Great rename", "--op-id", "op-pos-1", *common], client)
            self.assertEqual(c_ok, 0)
            self.assertNotIn("mr_url", o_ok["position"])
            self.assertEqual(o_ok["position"]["old_path"], "src/old_name.py")

            other_pos_file = root / "pos_ctx.json"
            other_pos_file.write_text(json.dumps(positions[0]), encoding="utf-8")
            c_op, o_op = _cli(["comment-line", "--url", MR_URL, "--position-file", str(other_pos_file), "--body", "Great rename", "--op-id", "op-pos-1", *common], client)
            self.assertEqual(c_op, EXIT_INVALID)
            self.assertEqual(o_op["error"]["code"], "op_id_request_mismatch")

            # Signed LAN bridge end-to-end staging & reconcile without duplicate POST
            qdir = root / "q"
            qdir.mkdir()
            kfile = root / "bridge.key"
            kfile.write_bytes(b"0123456789abcdef0123456789abcdef")
            dell_share = root / "dell_share"
            lenovo_share = root / "lenovo_share"
            cfg_file = root / "lan.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "schema": "task-runner/lan-bridge-config/1",
                        "queue_dir": str(qdir),
                        "key_file": str(kfile),
                        "key_format": "raw",
                        "lenovo_python": sys.executable,
                        "lenovo_checkout": str(REPO_ROOT),
                        "shared_dell_dir": str(dell_share),
                        "shared_lenovo_dir": str(lenovo_share),
                        "wait_seconds": 5.0,
                        "poll_seconds": 0.02,
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_bridge_config(config_path=cfg_file)
            store = StateStore(root / "bstate")
            key_bytes = kfile.read_bytes()
            orig_fetch = bridge.fetch_result

            def _sim_worker(qd: str, k: bytes, jid: str, **kw: Any) -> dict[str, Any]:
                job_obj = bridge.open_envelope((Path(qd) / "jobs" / f"{jid}.json").read_bytes(), k, expected_kind="job", expected_id=jid)
                cmd_text = job_obj["command"]
                staged_pos = list((dell_share / "t-gitlab-staging").glob("*-position-*.txt"))
                self.assertTrue(staged_pos and "--position-file" in cmd_text)
                pos_loaded = json.loads(staged_pos[0].read_text(encoding="utf-8"))
                out_r, _ = comment_line(client, mr_url=MR_URL, position=pos_loaded, body="Bridge line")
                bridge.publish(str(Path(qd) / "results"), jid, bridge.seal(bridge.build_result_payload(job_id=jid, status="completed", exit_code=0, stdout=json.dumps(out_r)), k))
                return orig_fetch(qd, k, jid, **kw)

            bridge.fetch_result = _sim_worker
            try:
                res_b, code_b = execute_via_bridge(command="comment-line", params={"url": MR_URL, "position": positions[0], "body": "Bridge line"}, cfg=cfg, store=store, op_id="op-bridge-pos")
            finally:
                bridge.fetch_result = orig_fetch
            self.assertEqual(code_b, 0)
            self.assertEqual(res_b["position"]["old_line"], 4)

            # Interrupted POST + local resume reconciles with 0 duplicate writes
            posts_before = api.post_count
            api.drop_next_post = True
            c_drop, _ = _cli(["comment-line", "--url", MR_URL, "--position-file", str(other_pos_file), "--body", "Unique bridge msg", "--op-id", "op-rec-pos", *common], client)
            self.assertEqual(c_drop, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(api.post_count, posts_before + 1)
            c_res, o_res = _cli(["resume", "--op-id", "op-rec-pos", *common], client)
            self.assertEqual(c_res, 0)
            self.assertTrue(o_res["reconciled"])
            self.assertEqual(api.post_count, posts_before + 1)
            _ = key_bytes

    def test_ac2_diff_head_pinning_limits_and_stale_prevention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--state-dir", str(Path(tmp) / "s"), "--chunk-dir", str(Path(tmp) / "c"), "--log-file", str(Path(tmp) / "l.jsonl")]

            # 1) Head moves during diff read -> exit 6, no inline_positions, fresh diff action only
            api_drift = RealisticDiffAndInlineAPI()
            api_drift.drift_after_diffs_to = SHA_B
            c_dr, o_dr = _cli(["diff", "--url", MR_URL, *common], GitLabClient(runner=api_drift))
            self.assertEqual(c_dr, EXIT_INCOMPLETE)
            self.assertTrue(o_dr["completeness"]["revision_changed"])
            self.assertFalse(o_dr["completeness"]["pinned"])
            self.assertEqual(o_dr["summary"]["inline_positions_count"], 0)
            self.assertIsNone(o_dr["first_inline_position"])
            self.assertEqual([a["kind"] for a in o_dr["next_actions"]], ["diff"])

            # 2) Version state without_files / timeout / overflow, unavailable versions, and too_large file
            for bad_ver, expected_flag in (
                ([{"id": 7, "state": "timeout"}], "server_limits_hit"),
                ([{"id": 7, "state": "without_files"}], "server_limits_hit"),
                ([], "versions_unavailable"),
                ([{"id": 7, "head_commit_sha": SHA_B}], "comprehensive"),
            ):
                api_lim = RealisticDiffAndInlineAPI()
                api_lim.versions = bad_ver
                c_l, o_l = _cli(["diff", "--url", MR_URL, *common], GitLabClient(runner=api_lim))
                self.assertEqual(c_l, EXIT_INCOMPLETE)
                self.assertFalse(o_l["completeness"]["comprehensive"])
                self.assertEqual(o_l["summary"]["inline_positions_count"], 0)
                self.assertNotIn("comment_line", [a["kind"] for a in o_l["next_actions"]])
                self.assertNotIn("approve", [a["kind"] for a in o_l["next_actions"]])
                if expected_flag != "comprehensive":
                    self.assertTrue(o_l["completeness"].get(expected_flag))

            api_unavail = RealisticDiffAndInlineAPI()
            api_unavail.versions_rc = 1
            c_u, o_u = _cli(["diff", "--url", MR_URL, *common], GitLabClient(runner=api_unavail))
            self.assertEqual(c_u, EXIT_INCOMPLETE)
            self.assertTrue(o_u["completeness"]["versions_unavailable"])

            # 3) Oversized chunk split keeps intact inline_positions objects
            many_pos = [
                {"mr_url": MR_URL, "position_type": "text", "base_sha": BASE_SHA, "start_sha": START_SHA, "head_sha": SHA_A, "old_path": "a.py", "new_path": "a.py", "new_line": i}
                for i in range(1, 20)
            ]
            pages = _chunk_items([{"old_path": "a.py", "new_path": "a.py", "diff": "+" * 1200, "inline_positions": many_pos}], max_bytes=1200)
            self.assertGreater(len(pages), 1)
            for pg in pages:
                self.assertLessEqual(len(json.dumps(pg).encode("utf-8")), 1200)


if __name__ == "__main__":
    unittest.main()
