"""Regression tests for P1-BLK-02..05, P1-MAJ-01..03, CLI entrypoint, and docs contract."""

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
from job_claim import CLAIM_SCHEMA, HELD_STATE  # noqa: E402
from t_gitlab.bridge_runner import load_bridge_config  # noqa: E402
from t_gitlab.chunks import _chunk_items, write_chunks  # noqa: E402
from t_gitlab.cli import _build_parser, main  # noqa: E402
from t_gitlab.core_ci import retry_job  # noqa: E402
from t_gitlab.core_mr import _strip_draft_prefix  # noqa: E402
from t_gitlab.core_reconcile import reconcile_mutation_readback  # noqa: E402
from t_gitlab.diff_parser import parse_unidiff_new_lines  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import TGitlabError  # noqa: E402
from t_gitlab.spec import COMMAND_SPECS, COMMON_OPTIONS  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/15"


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue().strip())


class FixesAndBridgeTests(unittest.TestCase):
    def _bridge_env(self, root: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
        q = root / "queue"
        q.mkdir(parents=True, exist_ok=True)
        key_file = root / "secret.key"
        key_file.write_bytes(b"0123456789abcdef0123456789abcdef")
        cfg = root / "lan-bridge.json"
        dell_sh = root / "shared_dell"
        lenovo_sh = root / "shared_lenovo"
        dell_sh.mkdir(exist_ok=True)
        lenovo_sh.mkdir(exist_ok=True)
        cfg.write_text(
            json.dumps(
                {
                    "schema": "task-runner/lan-bridge-config/1",
                    "queue_dir": str(q),
                    "key_file": str(key_file),
                    "key_format": "raw",
                    "lenovo_python": r"C:\fixture\python.exe",
                    "lenovo_checkout": r"C:\fixture\task-runner",
                    "shared_dell_dir": str(dell_sh),
                    "shared_lenovo_dir": str(lenovo_sh),
                    "wait_seconds": 10.0,
                    "poll_seconds": 0.05,
                }
            ),
            encoding="utf-8",
        )
        return q, key_file, cfg, dell_sh, lenovo_sh, root / "state"

    def test_bridge_config_defaults_key_error_and_alt_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, cfg_path, _, _, state_dir = self._bridge_env(root)
            loaded = load_bridge_config(
                overrides={
                    "queue": str(root / "queue"),
                    "key_file": str(root / "secret.key"),
                    "lenovo_python": r"C:\fixture\python.exe",
                    "lenovo_checkout": r"C:\fixture\task-runner",
                }
            )
            self.assertEqual(loaded["wait"], 600.0)
            self.assertEqual(loaded["poll"], 30.0)

            with self.assertRaises(TGitlabError) as ctx_time:
                load_bridge_config(config_path=cfg_path, overrides={"wait": 0})
            self.assertEqual(ctx_time.exception.exit_code, 2)

            # Missing HMAC key must raise TGitlabError(exit_code=2), not unhandled FileQueueError
            img = root / "s.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
            (root / "secret.key").unlink()
            code, out = _cli(
                [
                    "append-image", "--url", MR_URL, "--image-file", str(img),
                    "--alt", 'say "hi"', "--config", str(cfg_path),
                    "--state-dir", str(state_dir), "--log-file", str(root / "l.jsonl"),
                ]
            )
            self.assertEqual(code, 2)
            self.assertEqual(out["exit_code"], 2)
            self.assertEqual(out["error"]["code"], "bridge_key_error")
            self.assertIn("exit_code", TGitlabError("k", "m", exit_code=2).to_dict())

    def test_real_bridge_resume_after_crash_and_timeout_dispatches_read_only_reconcile(self) -> None:
        from t_gitlab.state import StateStore

        with parser_double(), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            q, key_file, cfg, _, _, state_dir = self._bridge_env(root)
            key = key_file.read_bytes()
            store = StateStore(state_dir)
            common = ["--config", str(cfg), "--state-dir", str(state_dir), "--log-file", str(root / "l.jsonl")]

            # 1) Worker crashed/timed out with empty stdout on initial resolve job
            dead_jid = "1" * 32
            (root / "shared_dell" / "stale.txt").write_text("stale", encoding="utf-8")
            store.upsert_operation(
                "op-crash-1",
                {
                    "command": "resolve",
                    "mode": "bridge",
                    "params": {"url": MR_URL, "discussion_id": "d-1", "resolved": True},
                    "pre_write": {},
                    "status": "submitted",
                    "job_id": dead_jid,
                    "staged_files": [str(root / "shared_dell" / "stale.txt")],
                },
            )
            bridge.publish(
                str(q / "jobs"), dead_jid,
                bridge.seal(bridge.build_job_payload(job_id=dead_jid, command="echo noop", working_directory=r"C:\fixture\task-runner"), key),
            )
            bridge.publish(
                str(q / "results"), dead_jid,
                bridge.seal(bridge.build_result_payload(job_id=dead_jid, status="failed", exit_code=-1, timed_out=True, stdout="", stderr="killed"), key),
            )

            orig_fetch = bridge.fetch_result

            def _fake_worker_fetch(qdir: str, k: bytes, jid: str, **kwargs: Any) -> dict[str, Any]:
                if jid not in (dead_jid, wait_jid):
                    req = bridge.open_envelope(bridge.read(str(Path(qdir) / "jobs"), jid), k, "job", jid)
                    self.assertIn("resume", req["command"])
                    bridge.publish(
                        str(Path(qdir) / "results"), jid,
                        bridge.seal(
                            bridge.build_result_payload(
                                job_id=jid, status="completed", exit_code=0,
                                stdout=json.dumps({"schema": "t-gitlab/1", "ok": True, "command": "resolve", "discussion_id": "d-1", "resolved": True, "verified": True}),
                            ),
                            k,
                        ),
                    )
                return orig_fetch(qdir, k, jid, **kwargs)

            wait_jid = "2" * 32
            bridge.fetch_result = _fake_worker_fetch
            try:
                code, out = _cli(["resume", "--op-id", "op-crash-1", *common])
            finally:
                bridge.fetch_result = orig_fetch

            self.assertEqual(code, 0)
            self.assertTrue(out["resumed"])
            self.assertTrue(out["verified"])
            self.assertTrue(bool(out.get("reconcile_job_id")))
            self.assertFalse((root / "shared_dell" / "stale.txt").exists())

            # 2) Reusing failed op-id refuses dead job_id re-fetch
            store.upsert_operation(
                "op-dead-reuse",
                {
                    "command": "resolve",
                    "mode": "bridge",
                    "request_digest": "same",
                    "status": "failed",
                    "terminal_outcome": "worker_timeout",
                    "job_id": "9" * 32,
                },
            )
            c_fail, out_fail = _cli(["resolve", "--url", MR_URL, "--discussion-id", "d-1", "--resolved", "--op-id", "op-dead-reuse", *common])
            self.assertIn(c_fail, (2, 5))
            self.assertIn(out_fail["error"]["code"], ("op_id_request_mismatch", "op_id_terminal_failure"))

            # 3) Signed claim lease waiting (fetch_timeout + waiting) exits 3 without submitting extra job
            store.upsert_operation(
                "op-claim-1",
                {"command": "approve", "mode": "bridge", "status": "submitted", "job_id": wait_jid},
            )
            job_env = bridge.seal(bridge.build_job_payload(job_id=wait_jid, command="echo wait", working_directory=r"C:\fixture\task-runner"), key)
            bridge.publish(str(q / "jobs"), wait_jid, job_env)
            claim_payload = {
                "schema": CLAIM_SCHEMA, "kind": "claim", "id": wait_jid,
                "owner": {"instance": "lenovo-1", "pid": 42}, "generation": "c" * 32,
                "state": HELD_STATE, "job_envelope_sha256": hashlib.sha256(job_env).hexdigest().lower(),
            }
            bridge.publish(str(q / "claims"), wait_jid, bridge.seal(claim_payload, key))
            jobs_before = len(list((q / "jobs").glob("*.json")))
            c_wait, o_wait = _cli(["resume", "--op-id", "op-claim-1", "--wait", "0.1", "--poll", "0.02", *common])
            self.assertEqual(c_wait, 3)
            self.assertEqual(o_wait["error"]["code"], "bridge_fetch_timeout")
            self.assertEqual(len(list((q / "jobs").glob("*.json"))), jobs_before)

    def test_chunk_splits_oversized_item_and_read_chunk_uses_shared_dell_dir(self) -> None:
        huge = [{"old_path": "a.py", "new_path": "a.py", "diff": "x" * 270000}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pages = _chunk_items(huge, 16000)
            self.assertGreater(len(pages), 10)
            meta = write_chunks(kind="diff", payload=huge, chunk_dir=root / "chunks", handle="op-big")
            for p in (root / "chunks" / meta["handle"]).glob("chunk-*.json"):
                self.assertLessEqual(p.stat().st_size, 16384)

            shared_dell = root / "sd"
            cdir = shared_dell / "t-gitlab-chunks"
            m2 = write_chunks(kind="discussions", payload=[{"id": 1, "body": "ok"}], chunk_dir=cdir, handle="op-sd-1")
            cfg = root / "cfg.json"
            cfg.write_text(
                json.dumps(
                    {
                        "schema": "task-runner/lan-bridge-config/1",
                        "queue_dir": str(root / "q"),
                        "key_file": str(root / "k"),
                        "lenovo_python": "python",
                        "lenovo_checkout": r"C:\fixture\task-runner",
                        "shared_dell_dir": str(shared_dell),
                    }
                ),
                encoding="utf-8",
            )
            code, out = _cli(
                ["read-chunk", "--handle", m2["handle"], "--chunk", "1", "--config", str(cfg), "--state-dir", str(root / "st"), "--log-file", str(root / "l.jsonl")]
            )
            self.assertEqual(code, 0)
            self.assertEqual(out["data"][0]["id"], 1)

    def test_unidiff_blank_line_draft_prefixes_resolve_mixed_notes_and_norm_path(self) -> None:
        line_map = parse_unidiff_new_lines("@@ -10,3 +10,3 @@\n ctx10\n\n+add12\n")
        self.assertEqual(line_map[12]["kind"], "added")
        self.assertEqual(_strip_draft_prefix("[Draft] (WIP) Fix bug"), "Fix bug")

        stored_position = {
            "position_type": "text", "old_path": "src/api.py", "new_path": "./src/api.py",
            "new_line": 6, "base_sha": SHA_B, "start_sha": SHA_B, "head_sha": SHA_A,
        }

        class _FakeClient:
            def __init__(self) -> None:
                self.mr = {
                    "iid": 15, "web_url": MR_URL, "state": "opened", "draft": True, "title": "Draft: T",
                    "description": "body ![a](/uploads/1/a.png)", "source_branch": "feat/x", "target_branch": "main",
                    "sha": SHA_A, "squash": True, "force_remove_source_branch": True,
                    "diff_refs": {"base_sha": SHA_B, "start_sha": SHA_B, "head_sha": SHA_A},
                }

            def get(self, host: str, path: str, **kwargs: Any) -> Any:
                if path.endswith("/discussions/d-mix"):
                    return {"id": "d-mix", "notes": [{"id": 1, "resolvable": True, "resolved": False}, {"id": 2, "resolvable": True, "resolved": True}]}
                if path.endswith("/merge_requests/15"):
                    return self.mr
                if "/diffs?" in path:
                    return [{"new_path": "src/api.py", "old_path": "src/api.py"}] if "&page=1" in path else []
                if path.endswith("/user"):
                    return {"username": "dev"}
                if path.endswith("/discussions"):
                    return [{"id": "d-pos", "notes": [{"id": 9, "body": "inline note", "author": {"username": "dev"}, "position": {**stored_position, "new_path": "src/api.py"}}]}]
                return []

            def paginate(self, host: str, path: str, **kwargs: Any) -> dict[str, Any]:
                return {"items": self.get(host, path, **kwargs), "completeness": {"comprehensive": True, "truncated": False}}

        fc = _FakeClient()
        out_mix, c_mix = reconcile_mutation_readback(fc, {"command": "resolve", "params": {"url": MR_URL, "discussion_id": "d-mix", "resolved": False}})
        self.assertEqual(c_mix, 5)
        self.assertFalse(out_mix["applied"])

        out_img, c_img = reconcile_mutation_readback(fc, {"command": "append-image", "params": {"url": MR_URL}, "pre_write": {"pre_description": "body", "uploaded_markdown": "![a](/uploads/1/a.png)", "upload_url": "/uploads/1/a.png"}})
        self.assertEqual(c_img, 0)
        self.assertEqual(out_img["upload_url"], "/uploads/1/a.png")

        out_cl, c_cl = reconcile_mutation_readback(fc, {"command": "comment-line", "params": {"url": MR_URL, "path": "./src/api.py", "new_line": 6, "expected_sha": SHA_A, "body": "inline note"}, "pre_write": {"baseline_complete": True, "actor": "dev", "head_sha": SHA_A, "position": stored_position, "existing_note_ids": []}})
        self.assertEqual(c_cl, 0)
        self.assertEqual(out_cl["discussion_id"], "d-pos")

        with self.assertRaises(TGitlabError) as ctx_bool:
            retry_job(fc, job_id=True, mr_url=MR_URL)  # type: ignore[arg-type]
        self.assertEqual(ctx_bool.exception.code, "invalid_job_id")

    def test_ci_fail_closed_sha_logging_parser_cli_entrypoint_and_docs_contract(self) -> None:
        class _CINoCommitAPI:
            def __call__(self, argv: list[str], *, input: Any = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                path = argv[-1]
                if path.endswith("/merge_requests/15"):
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"iid": 15, "web_url": MR_URL, "sha": SHA_A}), stderr="")
                if path.endswith("/jobs/77"):
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"id": 77, "name": "test", "status": "failed"}), stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "events.jsonl"
            c_sha, o_sha = _cli(
                ["job-log", "--url", MR_URL, "--job-id", "77", "--expected-sha", SHA_A, "--state-dir", str(Path(tmp) / "s"), "--log-file", str(log_file)],
                client=GitLabClient(runner=_CINoCommitAPI()),
            )
            self.assertEqual(c_sha, 1)
            self.assertEqual(o_sha["error"]["code"], "job_sha_unverifiable")
            events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(events[-1]["args"]["job_id"], 77)

            # Invalid CLI args still emits JSONL record with exit_code=2 (suppress argparse stderr in test output)
            with redirect_stdout(io.StringIO()):
                orig_err = sys.stderr
                sys.stderr = io.StringIO()
                try:
                    c_bad, o_bad = _cli(["overview", "--bogus-flag", "--log-file", str(log_file)])
                finally:
                    sys.stderr = orig_err
            self.assertEqual(c_bad, 2)
            self.assertEqual(o_bad["error"]["code"], "invalid_cli_args")
            events2 = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(events2[-1]["error_code"], "invalid_cli_args")

        # Parser options stay synchronized with spec.py
        parser_dests = {a.dest for a in _build_parser()._actions}
        spec_dests = {
            str(o["name"]).lstrip("-").replace("-", "_")
            for group in (COMMON_OPTIONS, *[s.get("options") or [] for s in COMMAND_SPECS])
            for o in group
            if str(o["name"]) != "--dry-run"
        }
        self.assertTrue(spec_dests.issubset(parser_dests))
        self.assertIn("plan", parser_dests)

        # Entrypoint CLI + docs contract
        proc = subprocess.run([sys.executable, str(SCRIPTS_DIR / "t-gitlab.py"), "workflows"], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0)
        wf = json.loads(proc.stdout)
        self.assertTrue(any("rebase" in str(step) for w in wf["workflows"] for step in (w.get("steps") or [])))
        doc = (REPO_ROOT / "docs" / "t-gitlab.md").read_text(encoding="utf-8")
        self.assertIn("t-gitlab.py", doc)
        self.assertIn("$cli workflows", doc)
        self.assertIn("rebase", doc)


if __name__ == "__main__":
    unittest.main()
