"""Regression tests for context-1..6: bounded previews, wire chunk budgets, pagination headers, and truthy next_actions."""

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
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402

MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/22"
SHA_A = "a" * 40
SHA_B = "b" * 40


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class _DictRunner:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def __call__(self, argv: list[str], *, input: Any = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        status, headers, body = self._handler(argv, input)
        if status >= 400:
            return subprocess.CompletedProcess(argv, 1, stdout=body, stderr=f"HTTP {status}")
        hdr_block = "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n" if "--include" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=hdr_block + body, stderr="")


class ThreeAxisContextTests(unittest.TestCase):
    def test_context_1_2_3_4_5_6_bounding_chunks_pagination_status_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            huge_discs = [
                {
                    "id": f"disc-{i}",
                    "notes": [
                        {"id": i * 10 + 1, "author": {"username": "rev"}, "resolvable": True, "resolved": False, "system": False, "body": ('Quote "a\\b" \U0001f680 ' + "x" * 100000)},
                        {"id": i * 10 + 2, "author": {"username": "dev"}, "resolvable": True, "resolved": False, "system": False, "body": "second note"},
                    ],
                }
                for i in range(1, 4)
            ]
            many_jobs = [{"id": 1000 + i, "name": f"job-{i}", "stage": "test", "status": "failed", "failure_reason": "script_failure", "commit": {"id": SHA_A}} for i in range(2000)]
            big_trace = "WARN: line " + ("Z" * 500000)
            many_diffs = [{"old_path": f"f{i}.py", "new_path": f"f{i}.py", "collapsed": True, "too_large": False, "diff": ""} for i in range(120)]

            def _page_slice(rows: list[Any], p: str) -> str:
                import re
                m = re.search(r"[?&]page=(\d+)", p)
                pg = int(m.group(1)) if m else 1
                return json.dumps(rows[(pg - 1) * 100 : pg * 100])

            def _api(argv: list[str], _inp: Any) -> tuple[int, dict[str, str], str]:
                p = argv[-1]
                if p.endswith("/merge_requests/22"):
                    return 200, {}, json.dumps({"iid": 22, "web_url": MR_URL, "title": "T", "state": "opened", "source_branch": "f", "target_branch": "main", "sha": SHA_A, "diff_refs": {"base_sha": SHA_B, "start_sha": SHA_B, "head_sha": SHA_A}, "head_pipeline": {"id": 88, "sha": SHA_A, "status": "failed"}})
                if p.endswith("/merge_requests/22/approvals"):
                    return 200, {}, json.dumps({"approvals_required": 0, "approvals_left": 0, "approved_by": []})
                if "/discussions" in p:
                    return 200, {}, _page_slice(huge_discs, p)
                if "/merge_requests/22/pipelines" in p:
                    return 200, {}, json.dumps([{"id": 88, "sha": SHA_A, "status": "failed"}] if "&page=1" in p else [])
                if p.endswith("/pipelines/88"):
                    return 200, {}, json.dumps({"id": 88, "sha": SHA_A, "status": "failed"})
                if "/pipelines/88/jobs" in p:
                    return 200, {}, _page_slice(many_jobs, p)
                if "/pipelines/88/trigger_jobs" in p or "/pipelines/88/bridges" in p:
                    return 200, {}, "[]"
                if p.endswith("/jobs/1001"):
                    return 200, {}, json.dumps({"id": 1001, "name": "job-1", "status": "failed", "commit": {"id": SHA_A}, "pipeline": {"id": 88}})
                if p.endswith("/jobs/1001/trace"):
                    return 200, {}, big_trace
                if "/diffs" in p:
                    return 200, {}, _page_slice(many_diffs, p)
                if "/versions" in p:
                    return 200, {}, json.dumps([{"id": 1, "head_commit_sha": SHA_A}] if "&page=1" in p else [])
                return 200, {}, "[]"

            client = GitLabClient(runner=_DictRunner(_api))
            cdir, sdir, lfile = str(root / "ch"), str(root / "st"), str(root / "l.jsonl")
            common_loc = ["--mode", "lenovo-local", "--chunk-dir", cdir, "--state-dir", sdir, "--log-file", lfile]

            # context-1 & context-3: bounded discussions preview + wire chunk budget w/ escapes+emoji + lossless reconstruction
            c_d, o_d = _cli(["discussions", "--url", MR_URL, *common_loc], client=client)
            self.assertEqual(c_d, 0)
            self.assertLess(len(json.dumps(o_d, ensure_ascii=True).encode("ascii")), 30000)
            self.assertTrue(o_d["summary"]["preview_truncated"])
            self.assertTrue(o_d["discussions"][0]["notes"][0]["body_truncated"])
            self.assertEqual(o_d["next_actions"][0]["kind"], "read_chunk")

            handle = o_d["chunks"]["handle"]
            reconstructed: dict[str, dict[int, list[tuple[int, str]]]] = {}
            chunk_n = 1
            while True:
                cc, oc = _cli(["read-chunk", "--handle", handle, "--chunk", str(chunk_n), "--chunk-dir", cdir, "--state-dir", sdir, "--log-file", lfile])
                self.assertEqual(cc, 0)
                wire_bytes = len(json.dumps(oc, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
                self.assertLessEqual(wire_bytes, 16384)
                for disc in oc["data"]:
                    notes_map = reconstructed.setdefault(disc["id"], {})
                    for note in disc["notes"]:
                        notes_map.setdefault(note["id"], []).append((note.get("body_part", 1), note["body"]))
                if not oc["has_more"]:
                    break
                chunk_n = oc["next_chunk"]
            for orig in huge_discs:
                for note in orig["notes"]:
                    joined = "".join(p for _, p in sorted(reconstructed[orig["id"]][note["id"]]))
                    self.assertEqual(joined, note["body"])

            # context-2: job-log bounded + overview failed jobs bounded & chunked + diff collapsed_files bounded
            c_jl, o_jl = _cli(["job-log", "--url", MR_URL, "--job-id", "1001", *common_loc], client=client)
            self.assertEqual(c_jl, 0)
            self.assertTrue(o_jl["summary"]["tail_truncated"])
            self.assertLess(len(json.dumps(o_jl, ensure_ascii=True).encode("ascii")), 22000)

            c_ov, o_ov = _cli(["overview", "--url", MR_URL, *common_loc], client=client)
            self.assertEqual(c_ov, 0)
            self.assertLess(len(json.dumps(o_ov, ensure_ascii=True).encode("ascii")), 25000)
            self.assertEqual(len(o_ov["failed_jobs"]), 25)
            self.assertTrue(o_ov["failed_jobs_truncated"])
            self.assertEqual(o_ov["pipeline"]["total_failed_jobs"], 2000)
            self.assertTrue(o_ov["pipeline"]["failed_job_ids_truncated"])
            self.assertIn("failed_jobs_chunks", o_ov)

            c_df, o_df = _cli(["diff", "--url", MR_URL, *common_loc], client=client)
            self.assertEqual(c_df, 6)
            self.assertEqual(len(o_df["completeness"]["collapsed_files"]), 50)
            self.assertEqual(o_df["completeness"]["collapsed_files_count"], 120)
            self.assertTrue(o_df["completeness"]["collapsed_files_truncated"])

            # Replay the emitted position through the documented PowerShell launcher.
            many_diffs[:] = [{"old_path": "a.py", "new_path": "a.py", "collapsed": False, "too_large": False, "diff": "@@ -1,0 +1,1 @@\n+x = 1\n"}]
            c_df2, o_df2 = _cli(["diff", "--url", MR_URL, *common_loc], client=client)
            self.assertEqual(c_df2, 0)
            cl_acts = [a["command"] for a in o_df2["next_actions"] if a["kind"] == "comment_line"]
            self.assertEqual(len(cl_acts), 1)
            if sys.platform == "win32":
                command = cl_acts[0].replace("t-gitlab", "& $py -B -X utf8 $cli", 1).replace("<comment>", "hello")
                script = f"$py = '{sys.executable}'; $cli = '{SCRIPTS_DIR / 't-gitlab.py'}'; {command} --plan --log-file NUL"
                replay = subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], capture_output=True, text=True)
                self.assertEqual(replay.returncode, 0, replay.stderr + replay.stdout)
                self.assertTrue(json.loads(replay.stdout)["planned"])

            # context-4: compact status omits request/pre_write/result blobs
            StateStore(sdir).upsert_operation("op-sec", {"command": "reply", "mode": "bridge", "status": "unknown", "params": {"body": "secret-payload"}, "pre_write": {"actor": "x"}, "result": {"raw": "secret"}})
            c_st, o_st = _cli(["status", "--op-id", "op-sec", "--state-dir", sdir, "--log-file", lfile])
            self.assertEqual(c_st, 3)
            for k in ("params", "pre_write", "result"):
                self.assertNotIn(k, o_st)
                self.assertNotIn(k, o_st["operation"])
            self.assertNotIn("secret-payload", json.dumps(o_st))

            # context-6: resolved-only discussions omits reply and emits resolve --unresolve
            huge_discs[:] = [{"id": "d-res", "notes": [{"id": 1, "resolvable": True, "resolved": True, "system": False, "body": "done"}]}]
            c_dr, o_dr = _cli(["discussions", "--url", MR_URL, *common_loc], client=client)
            self.assertEqual(c_dr, 0)
            self.assertEqual([a["command"] for a in o_dr["next_actions"] if a["kind"] == "resolve"], [f"t-gitlab resolve --url {MR_URL} --discussion-id d-res --unresolve"])
            self.assertNotIn("reply", {a["kind"] for a in o_dr["next_actions"]})

            # context-5: header x-next-page follows short page + malformed items fail closed + max_pages server_limits_hit=False
            def _hdr_api(argv: list[str], _inp: Any) -> tuple[int, dict[str, str], str]:
                p = argv[-1]
                if "hdrs" in p:
                    if "&page=1" in p:
                        return 200, {"x-next-page": "2"}, json.dumps([{"id": 1}])
                    if "&page=2" in p:
                        return 200, {"x-next-page": ""}, json.dumps([{"id": 2}])
                if "malformed" in p:
                    return 200, {}, json.dumps([{"id": 1}, "bad-item"])
                if "infinite" in p:
                    return 200, {}, json.dumps([{"id": i} for i in range(100)])
                return 200, {}, "[]"

            pclient = GitLabClient(runner=_DictRunner(_hdr_api))
            p_hdr = pclient.paginate("h", "/hdrs")
            self.assertEqual([x["id"] for x in p_hdr["items"]], [1, 2])
            self.assertTrue(p_hdr["completeness"]["comprehensive"])

            p_mal = pclient.paginate("h", "/malformed")
            self.assertFalse(p_mal["completeness"]["comprehensive"])
            self.assertTrue(any(r.startswith("page_1_malformed_items") for r in p_mal["completeness"]["reasons"]))

            p_inf = pclient.paginate("h", "/infinite", max_pages=3)
            self.assertFalse(p_inf["completeness"]["comprehensive"])
            self.assertFalse(p_inf["completeness"]["server_limits_hit"])
            self.assertEqual(p_inf["completeness"]["max_pages"], 3)


if __name__ == "__main__":
    unittest.main()
