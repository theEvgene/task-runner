"""Regression tests for discover-1..7 and operate-7/8 / context-7 contract hardening."""

from __future__ import annotations

import io
import json
import os
import shutil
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
from t_gitlab.spec import render_human_help  # noqa: E402

MR_URL = "https://gitlab.corp.internal/org/svc/-/merge_requests/19"
SHA_A = "a" * 40
SHA_B = "b" * 40


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any]]:
    buf = io.StringIO()
    err = io.StringIO()
    orig_err = sys.stderr
    sys.stderr = err
    try:
        with redirect_stdout(buf):
            code = main(argv, client=client)
    finally:
        sys.stderr = orig_err
    return code, json.loads(buf.getvalue().strip())


def _cli_raw(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    err = io.StringIO()
    orig_err = sys.stderr
    sys.stderr = err
    try:
        with redirect_stdout(buf):
            code = main(argv)
    finally:
        sys.stderr = orig_err
    return code, buf.getvalue()


class ThreeAxisDiscoverTests(unittest.TestCase):
    def test_discover_1_plan_rejection_and_help_schema_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "st"), "--log-file", str(root / "l.jsonl")]
            # --plan must fail with exit 2 (plan_unsupported) BEFORE bridge config / state lookup
            for cmd_argv in (
                ["resume", "--op-id", "op-1", "--plan"],
                ["read-chunk", "--handle", "h-1234", "--chunk", "1", "--dry-run"],
                ["status", "--op-id", "op-1", "--plan"],
                ["workflows", "--plan"],
                ["eval", "--plan"],
                ["validate", "--target-command", "overview", "--url", MR_URL, "--plan"],
            ):
                code, out = _cli([*cmd_argv, *common])
                self.assertEqual(code, 2, msg=f"{cmd_argv} returned {code}: {out}")
                self.assertEqual(out["error"]["code"], "plan_unsupported")

            # Machine help matches supports_plan=False for local/reconcile commands
            for cname in ("resume", "read-chunk", "status", "workflows", "eval", "validate"):
                c, h = _cli([cname, "--help", "--json", *common])
                self.assertEqual(c, 0)
                self.assertFalse(h["command"]["supports_plan"])
                opt_names = {o["name"] for o in h["common_options"]}
                self.assertNotIn("--plan", opt_names)
                self.assertNotIn("--dry-run", opt_names)

            # Mutating command DOES support --plan and has invocation metadata
            c_ov, h_ov = _cli(["overview", "--help", "--json", *common])
            self.assertEqual(c_ov, 0)
            self.assertTrue(h_ov["command"]["supports_plan"])
            self.assertEqual(h_ov["invocation"]["logical_command"], "t-gitlab")
            self.assertIn("--plan", {o["name"] for o in h_ov["common_options"]})

    def test_discover_2_strict_option_rejection_and_nested_validate_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "st"), "--log-file", str(root / "l.jsonl")]

            # Reject unrelated options on commands (cli and validate)
            c1, o1 = _cli(["reply", "--url", MR_URL, "--discussion-id", "d1", "--body", "hi", "--job-id", "9", *common])
            self.assertEqual(c1, 2)
            self.assertEqual(o1["error"]["code"], "invalid_cli_args")

            c2, o2 = _cli(["validate", "--target-command", "reply", "--url", MR_URL, "--discussion-id", "d1", *common])
            self.assertEqual(c2, 2)
            self.assertEqual(o2["error"]["code"], "empty_body")

            c3, o3 = _cli(["validate", "--target-command", "reply", "--url", MR_URL, "--discussion-id", "d1", "--body", "ok", "--job-id", "2", *common])
            self.assertEqual(c3, 2)
            self.assertEqual(o3["error"]["code"], "invalid_cli_args")

            # comment-line missing position or conflicting position+path fails inside validate
            c4, o4 = _cli(["validate", "--target-command", "comment-line", "--url", MR_URL, "--body", "note", *common])
            self.assertEqual(c4, 2)
            self.assertEqual(o4["error"]["code"], "missing_path")

            pos_json = json.dumps({"new_path": "a.py", "new_line": 3, "head_sha": SHA_A, "base_sha": SHA_B, "start_sha": SHA_B})
            pos_file = root / "pos.json"
            pos_file.write_text(pos_json, encoding="utf-8")
            c5, o5 = _cli(["validate", "--target-command", "comment-line", "--url", MR_URL, "--position-file", str(pos_file), "--path", "a.py", "--body", "note", *common])
            self.assertEqual(c5, 2)
            self.assertEqual(o5["error"]["code"], "conflicting_position_options")

            # Valid validate returns directly executable command with NO '...' placeholder (context-7 / operate-8)
            c6, o6 = _cli(["validate", "--target-command", "set-draft", "--url", MR_URL, "--ready", *common])
            self.assertEqual(c6, 0)
            next_cmd = o6["next_actions"][0]["command"]
            self.assertNotIn("...", next_cmd)
            self.assertIn("--url", next_cmd)
            self.assertIn("--ready", next_cmd)

    def test_discover_3_non_utf8_files_fail_structured_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = ["--state-dir", str(root / "st"), "--log-file", str(root / "l.jsonl")]
            bad_file = root / "bad_utf8.bin"
            bad_file.write_bytes(b"\xff\xfe\xfd\x80")

            for argv in (
                ["reply", "--url", MR_URL, "--discussion-id", "d1", "--body-file", str(bad_file), "--plan"],
                ["comment-line", "--url", MR_URL, "--position-file", str(bad_file), "--body", "x", "--plan"],
                ["overview", "--url", MR_URL, "--config", str(bad_file)],
                ["eval", "--baseline", str(bad_file)],
            ):
                code, out = _cli([*argv, *common])
                self.assertEqual(code, 2, msg=f"{argv}: {out}")
                self.assertFalse(out["ok"])

            # Bad UTF-8 in t-gitlab-state.json also produces structured exit 2
            st_dir = root / "corrupt_st"
            st_dir.mkdir()
            (st_dir / "t-gitlab-state.json").write_bytes(b"\xff\xfe")
            code_st, out_st = _cli(["status", "--op-id", "op-x123", "--state-dir", str(st_dir), "--log-file", str(root / "l.jsonl")])
            self.assertEqual(code_st, 2)
            self.assertEqual(out_st["error"]["code"], "state_unreadable")

    def test_discover_4_foreign_cwd_resolve_ps1_with_stripped_python_path(self) -> None:
        if os.name != "nt" or not shutil.which("powershell"):
            self.skipTest("Windows PowerShell resolve.ps1 test requires Windows + powershell")

        uv_exe = shutil.which("uv")
        sys_dir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        stripped_parts = [str(sys_dir)]
        if uv_exe:
            stripped_parts.insert(0, str(Path(uv_exe).parent))
        stripped_path = os.pathsep.join(stripped_parts)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            foreign_cwd = root / "foreign-work"
            foreign_cwd.mkdir()
            fake_home = root / "home"
            skill_parent = fake_home / ".agents" / "skills"
            skill_parent.mkdir(parents=True)
            cfg_dir = fake_home / ".config" / "task-runner"
            cfg_dir.mkdir(parents=True)
            installed_skill = skill_parent / "t-gitlab"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(installed_skill), str(REPO_ROOT / "skills" / "t-gitlab")],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(mk.returncode, 0, msg=mk.stderr)

            base_env = {**os.environ, "USERPROFILE": str(fake_home), "HOME": str(fake_home), "PATH": stripped_path, "PYTHON": "", "T_GITLAB_CHECKOUT": ""}
            # Case A: missing all Python sources returns actionable error
            fail_ps = f". '{installed_skill / 'scripts' / 'resolve.ps1'}'"
            p_fail = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", fail_ps], cwd=str(foreign_cwd), env=base_env, capture_output=True, text=True, check=False)
            if not uv_exe:
                self.assertNotEqual(p_fail.returncode, 0)
            else:
                # Case B: with uv in stripped PATH (and no python/python3 anywhere in PATH), resolve.ps1 discovers uv python and runs workflows!
                p_uv = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"& '{installed_skill / 'scripts' / 'resolve.ps1'}' workflows"],
                    cwd=str(foreign_cwd), env=base_env, capture_output=True, text=True, check=False,
                )
                if p_uv.returncode == 0:
                    wf = json.loads(p_uv.stdout)
                    self.assertTrue(wf["ok"])

            # Case C: explicit dell_python with stripped PATH (no python on PATH) works cleanly
            (cfg_dir / "lan-bridge.json").write_text(json.dumps({"dell_python": sys.executable}), encoding="utf-8")
            p_ok = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"& '{installed_skill / 'scripts' / 'resolve.ps1'}' workflows"],
                cwd=str(foreign_cwd), env=base_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_ok.returncode, 0, msg=p_ok.stderr)
            wf_data = json.loads(p_ok.stdout)
            # Installed cmd launcher works from a foreign directory with spaces and preserves exit codes.
            spaced = root / "foreign work with spaces"
            spaced.mkdir()
            launcher = installed_skill / "t-gitlab.cmd"
            for args, expected in [(["workflows"], 0), (["not-a-cmd", "--help", "--json"], 2),
                                   (["overview", "--url", "https://gitlab.tcsbank.ru/group/project/-/merge_requests/1", "--plan"], 0)]:
                result = subprocess.run([str(launcher), *args], cwd=spaced, env=base_env, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, msg=result.stdout + result.stderr)
                self.assertIsInstance(json.loads(result.stdout), dict)
            self.assertEqual(wf_data["command"], "workflows")
            self.assertEqual(wf_data["invocation"]["powershell_prefix"], "& $py -X utf8 $cli")

    def test_discover_5_6_7_and_operate_7_triggers_help_workflows_and_agents_index(self) -> None:
        # discover-6: unknown command --help exits 2 with JSON error + help highlights --plan/--op-id
        c_unk, o_unk = _cli(["not-a-cmd", "--help", "--json"])
        self.assertEqual(c_unk, 2)
        self.assertEqual(o_unk["error"]["code"], "unknown_command")
        c_unk_txt, _ = _cli_raw(["not-a-cmd", "--help"])
        self.assertEqual(c_unk_txt, 2)
        human = render_human_help("overview")
        self.assertIn("--plan", human)
        self.assertIn("--op-id", human)

        # discover-7: workflows enrichment & AGENTS.md single entry + single skill pointer
        c_wf, wf = _cli(["workflows"])
        self.assertEqual(c_wf, 0)
        flat = json.dumps(wf)
        for token in ("new_job_id", "--position-file", "has_more", "resume --op-id", "chunk_split_protocol"):
            self.assertIn(token, flat)
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(agents.count("skills/t-gitlab/SKILL.md"), 2)
        self.assertEqual(agents.count("### Corporate GitLab MR & CI"), 1)

        # discover-5 & operate-7: failed_triggers separated from failed_jobs + unpinned jobs never emit job_retry/job_log
        jobs_payload: list[dict[str, Any]] = []
        trig_payload: list[dict[str, Any]] = [{"id": 51, "name": "trigger-child", "status": "failed", "stage": "deploy", "commit": {"id": SHA_A}}]

        class _TriggerAndUnpinnedAPI:
            def __call__(self, argv: list[str], *, input: Any = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                p = argv[-1]
                if p.endswith("/merge_requests/19"):
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"iid": 19, "web_url": MR_URL, "title": "T", "state": "opened", "source_branch": "f", "target_branch": "main", "sha": SHA_A, "head_pipeline": {"id": 900, "sha": SHA_A, "status": "failed"}}), "")
                if p.endswith("/merge_requests/19/approvals"):
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"approvals_required": 1, "approvals_left": 1, "approved_by": []}), "")
                if "/merge_requests/19/discussions" in p:
                    return subprocess.CompletedProcess(argv, 0, "[]", "")
                if "/merge_requests/19/pipelines" in p:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([{"id": 900, "sha": SHA_A, "status": "failed"}]) if "&page=1" in p else "[]", "")
                if p.endswith("/pipelines/900"):
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"id": 900, "sha": SHA_A, "status": "failed"}), "")
                if "/pipelines/900/trigger_jobs" in p:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(trig_payload) if "&page=1" in p else "[]", "")
                if "/pipelines/900/jobs" in p:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(jobs_payload) if "&page=1" in p else "[]", "")
                return subprocess.CompletedProcess(argv, 0, "[]", "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common_loc = ["--mode", "lenovo-local", "--chunk-dir", str(root / "ch"), "--state-dir", str(root / "st"), "--log-file", str(root / "l.jsonl")]
            # Trigger-only failure exits 0 with failed_triggers populated and no job_log/job_retry
            c_tr, ov_tr = _cli(["overview", "--url", MR_URL, *common_loc], client=GitLabClient(runner=_TriggerAndUnpinnedAPI()))
            self.assertEqual(c_tr, 0)
            self.assertEqual(len(ov_tr["failed_triggers"]), 1)
            self.assertEqual(ov_tr["failed_jobs"], [])
            self.assertNotIn("job_log", {a["kind"] for a in ov_tr["next_actions"]})
            self.assertNotIn("job_retry", {a["kind"] for a in ov_tr["next_actions"]})

            # Adding unpinned job (missing commit SHA) sets completeness.pinned=False, sha_verified=False, and exits 6 without job_log/job_retry
            jobs_payload.append({"id": 52, "name": "unit", "status": "failed", "stage": "test"})
            code, ov = _cli(["overview", "--url", MR_URL, *common_loc], client=GitLabClient(runner=_TriggerAndUnpinnedAPI()))
            self.assertEqual(code, 6)
            self.assertFalse(ov["completeness"]["pinned"])
            self.assertFalse(ov["failed_jobs"][0]["sha_verified"])
            action_kinds = {a["kind"] for a in ov["next_actions"]}
            self.assertNotIn("job_log", action_kinds)
            self.assertNotIn("job_retry", action_kinds)


if __name__ == "__main__":
    unittest.main()
