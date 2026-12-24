"""Focused contract & runtime tests for AC1-AC4: Dell fail-closed auto mode, skill discovery, and routing."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from t_gitlab.chunks import write_chunks  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.models import EXIT_INVALID, EXIT_OK  # noqa: E402
from t_gitlab.state import StateStore, compute_op_request_digest  # noqa: E402

MR_URL = "https://git.example.com/group/proj/-/merge_requests/17"
HEAD_SHA = "a" * 40


def _cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    return code, json.loads(buf.getvalue())


def _extract_ps_discovery_block(skill_text: str) -> str:
    match = re.search(r"```powershell\r?\n(.*?)\r?\n```", skill_text, re.S)
    assert match is not None, "Expected PowerShell discovery block in skills/t-gitlab/SKILL.md"
    return match.group(1)


class RuntimeFailClosedAndPreservationTests(unittest.TestCase):
    def test_auto_mode_fails_closed_without_config_and_ignores_implicit_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "fake-home"
            fake_home.mkdir()
            state_dir = str(root / "state")
            log_file = str(root / "cli.jsonl")
            common = ["--state-dir", state_dir, "--log-file", log_file]

            for env_patch in (
                {"USERPROFILE": str(fake_home), "HOME": str(fake_home), "T_GITLAB_LOCAL": ""},
                {"USERPROFILE": str(fake_home), "HOME": str(fake_home), "T_GITLAB_LOCAL": "1"},
            ):
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    with mock.patch.object(GitLabClient, "get", side_effect=AssertionError("must not call GitLab locally")), \
                         mock.patch("subprocess.run", side_effect=AssertionError("must not invoke subprocess dp glab")):
                        code, out = _cli(["overview", "--url", MR_URL, *common])
                        self.assertEqual(code, EXIT_INVALID)
                        self.assertFalse(out["ok"])
                        self.assertEqual(out["error"]["code"], "bridge_config_missing")
                        self.assertIn("lan-bridge.json", out["error"]["hint"])

                        code_w, out_w = _cli(["set-draft", "--url", MR_URL, "--ready", *common])
                        self.assertEqual(code_w, EXIT_INVALID)
                        self.assertFalse(out_w["ok"])
                        self.assertEqual(out_w["error"]["code"], "bridge_config_missing")

                        # --reconcile-b64 and non-bridge interrupted ops must also refuse local GitLab in auto mode
                        snap = base64.urlsafe_b64encode(
                            json.dumps({"op_id": "op-r", "command": "set-draft", "params": {"url": MR_URL, "draft": False}}).encode("utf-8")
                        ).decode("ascii")
                        code_rec, out_rec = _cli(["resume", "--op-id", "op-r", "--reconcile-b64", snap, *common])
                        self.assertEqual(code_rec, EXIT_INVALID)
                        self.assertEqual(out_rec["error"]["code"], "bridge_config_missing")

                        store = StateStore(state_dir)
                        store.upsert_operation(
                            "op-local-inprogress",
                            {
                                "command": "set-draft",
                                "mode": "lenovo-local",
                                "params": {"url": MR_URL, "draft": False},
                                "request_digest": compute_op_request_digest("set-draft", {"url": MR_URL, "draft": False}),
                                "status": "in_progress",
                            },
                        )
                        code_res, out_res = _cli(["resume", "--op-id", "op-local-inprogress", *common])
                        self.assertEqual(code_res, EXIT_INVALID)
                        self.assertEqual(out_res["error"]["code"], "bridge_config_missing")

    def test_auto_mode_even_with_complete_config_refuses_implicit_local_override_for_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue_dir = root / "queue"
            queue_dir.mkdir()
            key_file = root / "hmac.key"
            key_file.write_bytes(b"k" * 32)
            cfg_file = root / "lan-bridge.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "schema": "task-runner/lan-bridge-config/1",
                        "queue_dir": str(queue_dir),
                        "key_file": str(key_file),
                        "lenovo_python": "C:\\Python\\python.exe",
                        "lenovo_checkout": "C:\\repo\\task-runner",
                    }
                ),
                encoding="utf-8",
            )
            state_dir = str(root / "state")
            log_file = str(root / "cli.jsonl")
            snap = base64.urlsafe_b64encode(
                json.dumps({"op_id": "op-r2", "command": "set-draft", "params": {"url": MR_URL, "draft": False}}).encode("utf-8")
            ).decode("ascii")
            with mock.patch.dict(os.environ, {"T_GITLAB_LOCAL": "1"}, clear=False):
                with mock.patch.object(GitLabClient, "get", side_effect=AssertionError("must not run local dp glab")):
                    code, out = _cli(["resume", "--op-id", "op-r2", "--reconcile-b64", snap, "--config", str(cfg_file), "--state-dir", state_dir, "--log-file", log_file])
            self.assertEqual(code, EXIT_INVALID)
            self.assertEqual(out["error"]["code"], "local_execution_disallowed")

    def test_explicit_lenovo_local_injected_double_and_offline_paths_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "empty-home"
            fake_home.mkdir()
            state_dir = root / "state"
            chunk_dir = root / "chunks"
            log_file = root / "cli.jsonl"
            common = ["--state-dir", str(state_dir), "--log-file", str(log_file)]

            with mock.patch.dict(os.environ, {"USERPROFILE": str(fake_home), "HOME": str(fake_home), "T_GITLAB_LOCAL": "1"}, clear=False):
                # 1. Offline --help --json, workflows, validate, eval
                proc_help = subprocess.run(
                    [sys.executable, "-X", "utf8", str(SCRIPTS_DIR / "t-gitlab.py"), "--help", "--json"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc_help.returncode, EXIT_OK)
                self.assertEqual(json.loads(proc_help.stdout)["program"], "t-gitlab")

                c_wf, o_wf = _cli(["workflows", *common])
                self.assertEqual(c_wf, EXIT_OK)
                self.assertTrue(o_wf["ok"])
                branch_command = json.loads(proc_help.stdout)["push_branch_without_mr"]["command"]
                self.assertIn("scripts/dell_lan/branch_push.py", branch_command)
                self.assertTrue(any(branch_command in workflow["steps"] for workflow in o_wf["workflows"]))

                c_val, o_val = _cli(["validate", "--target-command", "set-draft", "--url", MR_URL, "--ready", *common])
                self.assertEqual(c_val, EXIT_OK)
                self.assertTrue(o_val["ok"])

                c_eval, o_eval = _cli(["eval", *common])
                self.assertEqual(c_eval, EXIT_OK)
                self.assertTrue(o_eval["ok"])

                # 2. Offline --plan & --dry-run (read + write)
                c_p1, o_p1 = _cli(["overview", "--url", MR_URL, "--plan", *common])
                self.assertEqual(c_p1, EXIT_OK)
                self.assertTrue(o_p1["planned"])

                for flag in ("--plan", "--dry-run"):
                    with self.subTest(command="discussions", flag=flag):
                        with mock.patch("t_gitlab.cli.execute_via_bridge", side_effect=AssertionError("offline plan dispatched a job")):
                            code, discussion_plan = _cli(["discussions", "--url", MR_URL, "--unresolved", flag, *common])
                        self.assertEqual(code, EXIT_OK)
                        self.assertTrue(discussion_plan["planned"])

                c_p2, o_p2 = _cli(["set-draft", "--url", MR_URL, "--ready", "--dry-run", *common])
                self.assertEqual(c_p2, EXIT_OK)
                self.assertTrue(o_p2["planned"])

                # 3. Local read-chunk without bridge config
                chunk_info = write_chunks(kind="diff", payload=[{"new_path": "a.py", "diff": "@@ -1 +1 @@\n+x"}], chunk_dir=chunk_dir, handle="diff-offline")
                c_chk, o_chk = _cli(["read-chunk", "--handle", chunk_info["handle"], "--chunk", "1", "--chunk-dir", str(chunk_dir), *common])
                self.assertEqual(c_chk, EXIT_OK)
                self.assertEqual(o_chk["handle"], "diff-offline")

                # 4. Offline status & completed readback resume without bridge config
                store = StateStore(state_dir)
                store.upsert_operation(
                    "op-done-1",
                    {
                        "command": "set-draft",
                        "mode": "bridge",
                        "params": {"url": MR_URL, "draft": False},
                        "status": "completed",
                        "job_id": "job-123",
                        "result": {"schema": "t-gitlab/1", "ok": True, "command": "set-draft"},
                    },
                )
                c_st, o_st = _cli(["status", "--op-id", "op-done-1", *common])
                self.assertEqual(c_st, EXIT_OK)
                self.assertTrue(o_st["ok"])
                c_done, o_done = _cli(["resume", "--op-id", "op-done-1", *common])
                self.assertEqual(c_done, EXIT_OK)
                self.assertTrue(o_done["resumed"])

                # 5. Injected client test double works cleanly in auto mode
                def fake_runner(argv, *, input=None, **kwargs):
                    method = argv[argv.index("--method") + 1]
                    path = argv[-1]
                    if method in ("GET", "PUT") and path.endswith("/merge_requests/17"):
                        return subprocess.CompletedProcess(
                            argv,
                            0,
                            stdout=json.dumps({"iid": 17, "web_url": MR_URL, "state": "opened", "draft": False, "title": "Ready", "sha": HEAD_SHA, "squash": True, "remove_source_branch": True}),
                            stderr="",
                        )
                    raise AssertionError(f"Unexpected call {method} {path}")

                c_inj, o_inj = _cli(["set-draft", "--url", MR_URL, "--ready", *common], client=GitLabClient(runner=fake_runner))
                self.assertEqual(c_inj, EXIT_OK)
                self.assertTrue(o_inj["verified"])

                # 6. Explicit --mode lenovo-local executes local worker path (without hitting real dp)
                calls: list[str] = []

                def fake_worker_get(self_client, host, path):
                    calls.append(f"GET {host} {path}")
                    return {"iid": 17, "web_url": MR_URL, "state": "opened", "draft": False, "title": "Test", "sha": HEAD_SHA}

                def fake_worker_put(self_client, host, path, payload):
                    calls.append(f"PUT {host} {path}")
                    return {"iid": 17, "web_url": MR_URL, "state": "opened", "draft": False, "title": "Test", "sha": HEAD_SHA}

                def fake_worker_paginate(self_client, host, path, **kwargs):
                    return {"items": []}

                with mock.patch.object(GitLabClient, "get", fake_worker_get), mock.patch.object(GitLabClient, "put", fake_worker_put), mock.patch.object(GitLabClient, "paginate", fake_worker_paginate):
                    c_ll, o_ll = _cli(["--mode", "lenovo-local", "set-draft", "--url", MR_URL, "--ready", *common])
                self.assertEqual(c_ll, EXIT_OK)
                self.assertTrue(o_ll["verified"])
                mr_calls = [c for c in calls if c.endswith("/merge_requests/17")]
                self.assertEqual([c.split()[0] for c in mr_calls], ["GET", "PUT", "GET"])
                diag_calls = {c for c in calls if not c.endswith("/merge_requests/17")}
                self.assertEqual(len(diag_calls), 2)
                self.assertTrue(any(c.endswith("/approvals") and c.startswith("GET ") for c in diag_calls))
                self.assertTrue(any(c.endswith("/status_checks") and c.startswith("GET ") for c in diag_calls))


class SkillDiscoveryAndRoutingContractTests(unittest.TestCase):
    def test_powershell_discovery_works_from_unrelated_cwd(self) -> None:
        if os.name != "nt" or not shutil.which("powershell"):
            self.skipTest("Windows PowerShell junction discovery check requires Windows + powershell")

        skill_text = (REPO_ROOT / "skills" / "t-gitlab" / "SKILL.md").read_text(encoding="utf-8")
        ps_snippet = _extract_ps_discovery_block(skill_text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unrelated_cwd = root / "other-project"
            unrelated_cwd.mkdir()
            fake_profile = root / "user-profile"
            skills_dir = fake_profile / ".agents" / "skills"
            skills_dir.mkdir(parents=True)
            cfg_dir = fake_profile / ".config" / "task-runner"
            cfg_dir.mkdir(parents=True)
            junction_path = skills_dir / "t-gitlab"
            mk = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junction_path), str(REPO_ROOT / "skills" / "t-gitlab")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(mk.returncode, 0, f"mklink /J failed: {mk.stdout} {mk.stderr}")

            # Case 1: dell_python from lan-bridge.json
            (cfg_dir / "lan-bridge.json").write_text(json.dumps({"dell_python": sys.executable}), encoding="utf-8")
            script_body = "\n".join(
                [
                    ps_snippet,
                    "& $py -X utf8 $cli --help --json",
                    "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }",
                    "Write-Output \"DISCOVERED_CLI=$cli\"",
                    "Write-Output \"DISCOVERED_PY=$py\"",
                ]
            )
            env = {**os.environ, "USERPROFILE": str(fake_profile), "PYTHON": ""}
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script_body],
                cwd=str(unrelated_cwd),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            expected_cli = str((REPO_ROOT / "scripts" / "t-gitlab.py").resolve()).lower()
            self.assertIn(f"discovered_cli={expected_cli}", proc.stdout.lower())
            self.assertIn(f"discovered_py={str(Path(sys.executable)).lower()}", proc.stdout.lower())
            first_line = proc.stdout.splitlines()[0]
            help_json = json.loads(first_line)
            self.assertEqual(help_json["program"], "t-gitlab")

            # Case 2: fallback via $env:PYTHON without lan-bridge.json
            (cfg_dir / "lan-bridge.json").unlink()
            env_fallback = {**os.environ, "USERPROFILE": str(fake_profile), "PYTHON": sys.executable}
            proc2 = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    ps_snippet + f"\n& $py -X utf8 $cli validate --target-command set-draft --url {MR_URL} --ready",
                ],
                cwd=str(unrelated_cwd),
                env=env_fallback,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, f"stdout={proc2.stdout}\nstderr={proc2.stderr}")
            val_json = json.loads(proc2.stdout.strip())
            self.assertTrue(val_json["ok"])
            self.assertEqual(val_json["target_command"], "set-draft")

    def test_skill_has_russian_triggers_offline_help_and_op_id_recovery(self) -> None:
        skill = (REPO_ROOT / "skills" / "t-gitlab" / "SKILL.md").read_text(encoding="utf-8")
        lines = skill.splitlines()
        self.assertEqual(lines[0], "---")
        end = lines.index("---", 1)
        frontmatter = "\n".join(lines[1:end])
        self.assertIn("name: t-gitlab", frontmatter)
        for token in (
            "Ready",
            "Draft",
            "diff",
            "CI",
            "t-gitlab.py",
            "--help --json",
            "workflows",
            "validate",
            "--plan",
            "--op-id",
            "status",
            "resume",
            "bridge_config_missing",
            "pipeline-verify",
            "docs/pipeline-observer.md",
            "docs/dell-lan.md",
            "skills/mirror-mr/SKILL.md",
        ):
            self.assertIn(token, skill)
        # Russian intent triggers
        for ru in ("открой", "сделай MR Ready", "diff", "комментар", "ребейз", "джоб", "ретрай", "закрой"):
            self.assertIn(ru.lower(), skill.lower())

    def test_agents_lan_skills_and_docs_route_and_disambiguate_correctly(self) -> None:
        agents = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        entry_section = agents.split("## Agent entry")[1].split("## Agent skills")[0]
        idx_tgit = entry_section.index("skills/t-gitlab/SKILL.md")
        for secondary in (
            "docs/pipeline-observer.md",
            "docs/lan-bridge.md",
            "docs/dell-lan.md",
            "docs/dell-lan-standalone.md",
            "skills/mirror-mr/SKILL.md",
        ):
            self.assertLess(idx_tgit, entry_section.index(secondary), f"t-gitlab should route before {secondary}")
        self.assertIn("skills/t-gitlab/SKILL.md", agents.split("## Agent skills")[1])

        bridge_skill = (REPO_ROOT / "skills" / "lan-task-bridge" / "SKILL.md").read_text(encoding="utf-8")
        dell_skill = (REPO_ROOT / "skills" / "dell-lan-local-dev" / "SKILL.md").read_text(encoding="utf-8")
        for skill_body, marker in (
            (bridge_skill, "scripts/lan_bridge/lan_bridge.py"),
            (dell_skill, "docs/dell-lan.md"),
        ):
            self.assertLess(skill_body.index("skills/t-gitlab/SKILL.md"), skill_body.index(marker))
            self.assertIn("docs/t-gitlab.md", skill_body)
            self.assertIn("docs/pipeline-observer.md", skill_body)
            self.assertIn("skills/mirror-mr/SKILL.md", skill_body)
            self.assertNotIn("docs/mr-ready.md", skill_body)

        tgit_doc = (REPO_ROOT / "docs" / "t-gitlab.md").read_text(encoding="utf-8")
        pipe_doc = (REPO_ROOT / "docs" / "pipeline-observer.md").read_text(encoding="utf-8")
        for doc_body in (tgit_doc, pipe_doc):
            self.assertIn("skills/t-gitlab/SKILL.md", doc_body)
            self.assertIn("docs/dell-lan.md", doc_body)
            self.assertIn("docs/mirror-mr.md", doc_body)
        self.assertIn("pipeline-verify", tgit_doc)
        self.assertIn("pipeline-verify", pipe_doc)
        self.assertIn("docs/pipeline-observer.md", tgit_doc)
        self.assertNotIn("docs/mr-ready.md", tgit_doc)
        self.assertNotIn("docs/mr-ready.md", pipe_doc)


if __name__ == "__main__":
    unittest.main()
