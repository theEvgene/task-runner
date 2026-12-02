"""Vertical slice 1 tests: discussions -> verified reply, chunk reads, reconciliation, signed queue."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "lan_bridge"))

import lan_bridge as bridge  # noqa: E402
from t_gitlab.cli import main  # noqa: E402
from t_gitlab.core_reconcile import reconcile_mutation_readback  # noqa: E402
from t_gitlab.core_write import reply_discussion  # noqa: E402
from t_gitlab.models import EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.spec import COMMAND_SPECS, MAX_COMMANDS_THRESHOLD  # noqa: E402


class FakeGitLabAPI:
    """Deterministic fake dp glab api runner for Slice 1 tests."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.user = {"id": 42, "username": "agent-bot"}
        self.discussions: list[dict[str, Any]] = [
            {
                "id": "disc-bot-1",
                "individual_note": False,
                "notes": [
                    {
                        "id": 101,
                        "author": {"username": "reviewer-human", "bot": False},
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "body": "Please clarify why this retry stays bounded.",
                    },
                    {
                        "id": 102,
                        "author": {"username": "ci-helper", "bot": True},
                        "system": False,
                        "resolvable": True,
                        "resolved": False,
                        "body": "Lint reminder from bot.",
                    },
                    {
                        "id": 103,
                        "author": {"username": "gitlab", "bot": False},
                        "system": True,
                        "resolvable": False,
                        "resolved": None,
                        "body": "changed this line in version 2 of the diff",
                    },
                ],
            },
            {
                "id": "disc-resolved-2",
                "individual_note": False,
                "notes": [
                    {
                        "id": 201,
                        "author": {"username": "alice", "bot": False},
                        "system": False,
                        "resolvable": True,
                        "resolved": True,
                        "body": "Fixed in previous commit.",
                    }
                ],
            },
            {
                "id": "disc-system-only-3",
                "individual_note": True,
                "notes": [
                    {
                        "id": 301,
                        "author": {"username": "alice", "bot": False},
                        "system": True,
                        "resolvable": False,
                        "resolved": None,
                        "body": "assigned to @alice",
                    }
                ],
            },
        ]
        self.next_note_id = 900
        self.drop_next_post_readback = False
        self.fail_after_post = False
        self.force_proxy_once = False
        self.force_partial_pagination = False

    def __call__(self, argv: list[str], *, input=None, env=None, **kwargs) -> subprocess.CompletedProcess:
        host = argv[argv.index("--hostname") + 1]
        method = argv[argv.index("--method") + 1]
        path = argv[-1]
        assert kwargs.get("stdin") == subprocess.DEVNULL
        body = json.loads(Path(argv[argv.index("--input") + 1]).read_text(encoding="utf-8")) if "--input" in argv else None
        self.calls.append({"host": host, "method": method, "path": path, "body": body, "env": env or {}})

        if self.force_proxy_once and "HTTP_PROXY" in (env or {}):
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="proxyconnect tcp: dial tcp 127.0.0.1:9: connectex: connection refused"
            )

        if path == "/user" and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.user), stderr="")

        if "/discussions?" in path and method == "GET":
            if self.force_partial_pagination and "page=2" in path:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 503 Service Unavailable")
            if self.force_partial_pagination and "&page=1" in path:
                # Emit 100 entries to force page 2 attempt
                hundred = [
                    {
                        "id": f"disc-p-{i}",
                        "individual_note": False,
                        "notes": [
                            {
                                "id": 1000 + i,
                                "author": {"username": "bob", "bot": False},
                                "system": False,
                                "resolvable": True,
                                "resolved": False,
                                "body": f"Finding {i}",
                            }
                        ],
                    }
                    for i in range(100)
                ]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(hundred), stderr="")
            if "&page=1" in path:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.discussions), stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        if path.endswith("/discussions/disc-bot-1") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.discussions[0]), stderr="")

        if path.endswith("/discussions/disc-resolved-2") and method == "GET":
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.discussions[1]), stderr="")

        if path.endswith("/discussions/disc-bot-1/notes") and method == "POST":
            self.next_note_id += 1
            nid = self.next_note_id
            note = {
                "id": nid,
                "author": {"username": self.user["username"], "bot": False},
                "system": False,
                "resolvable": True,
                "resolved": False,
                "body": body["body"],
            }
            if not self.drop_next_post_readback:
                self.discussions[0]["notes"].append(note)
            if self.fail_after_post:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="connection reset after send")
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(note), stderr="")

        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=f"HTTP 404 unhandled mock path {method} {path}")


def _run_cli(argv: list[str], client: GitLabClient | None = None) -> tuple[int, dict[str, Any] | str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv, client=client)
    raw = buf.getvalue().strip()
    try:
        return code, json.loads(raw)
    except json.JSONDecodeError:
        return code, raw


class Slice1DiscussionsReplyTests(unittest.TestCase):
    MR_URL = "https://gitlab.corp.internal/platform/task-runner/-/merge_requests/88"

    def test_matching_reply_without_note_id_remains_unknown(self) -> None:
        client = mock.Mock(spec=GitLabClient)
        actor = {"username": "agent-bot"}
        for id_fields in ({}, {"id": []}, {"id": True}):
            with self.subTest(id_fields=id_fields):
                client.get.side_effect = [actor, {"notes": [{**id_fields, "author": actor, "body": "done"}]}]
                result, code = reconcile_mutation_readback(client, {
                    "command": "reply", "op_id": "interrupted",
                    "params": {"url": self.MR_URL, "discussion_id": "discussion", "body": "done"},
                    "pre_write": {"actor": "agent-bot", "existing_note_ids": []},
                })
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
                self.assertFalse(result.get("verified"))
                self.assertNotIn("note_url", result)

    def test_reply_requires_valid_post_and_readback_ids(self) -> None:
        actor = {"username": "agent-bot"}
        for posted, observed in ((True, True), (0, 0), ("abc", "abc"), (1, True), (1, 1.0)):
            with self.subTest(posted=posted, observed=observed):
                client = mock.Mock(spec=GitLabClient)
                client.post.return_value = {"id": posted}
                client.get.side_effect = [actor, {"id": "discussion"}, {
                    "notes": [{"id": observed, "author": actor, "body": "done"}],
                }]
                with self.assertRaises(TGitlabError) as raised:
                    reply_discussion(client, mr_url=self.MR_URL, discussion_id="discussion", body="done")
                self.assertEqual(raised.exception.exit_code, EXIT_UNKNOWN_MUTATION)

    def test_derived_help_and_workflows_offline(self) -> None:
        self.assertLessEqual(len(COMMAND_SPECS), MAX_COMMANDS_THRESHOLD)
        code, help_json = _run_cli(["--help", "--json"])
        self.assertEqual(code, 0)
        assert isinstance(help_json, dict)
        self.assertGreaterEqual(help_json["command_count"], 18)
        self.assertLessEqual(help_json["command_count"], MAX_COMMANDS_THRESHOLD)

        code_h, help_text = _run_cli(["--help"])
        self.assertEqual(code_h, 0)
        assert isinstance(help_text, str)
        self.assertIn("AGENT WORKFLOW GUIDE", help_text)

        code_w, wf = _run_cli(["workflows"])
        self.assertEqual(code_w, 0)
        self.assertTrue(wf["ok"])

        code_v, val = _run_cli(["validate", "--target-command", "reply", "--url", self.MR_URL, "--discussion-id", "d1", "--body", "ok"])
        self.assertEqual(code_v, 0)
        self.assertTrue(val["ok"])

        code_bad, bad = _run_cli(["validate", "--target-command", "reply", "--url", "http://bad/x", "--discussion-id", "d1", "--body", "ok"])
        self.assertEqual(code_bad, 2)
        self.assertEqual(bad["error"]["code"], "invalid_mr_url")

    def test_discussions_filters_and_verified_reply_slice(self) -> None:
        fake = FakeGitLabAPI()
        fake.force_proxy_once = True
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / "state")
            chunk_dir = str(Path(tmp) / "chunks")
            log_file = str(Path(tmp) / "logs" / "events.jsonl")

            with unittest.mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9"}):
                client = GitLabClient(runner=fake)
                code, disc_out = _run_cli(
                    [
                        "discussions",
                        "--url",
                        self.MR_URL,
                        "--unresolved",
                        "--state-dir",
                        state_dir,
                        "--chunk-dir",
                        chunk_dir,
                        "--log-file",
                        log_file,
                    ],
                    client=client,
                )
            self.assertEqual(code, 0)
            self.assertTrue(disc_out["ok"])
            self.assertEqual(disc_out["summary"]["total_discussions"], 1)
            notes = disc_out["discussions"][0]["notes"]
            self.assertEqual(len(notes), 2)  # human + bot kept, system note excluded
            self.assertEqual([n["author"] for n in notes], ["reviewer-human", "ci-helper"])
            kinds = [a["kind"] for a in disc_out["next_actions"]]
            self.assertEqual(len(kinds), len(set(kinds)))

            # Plan reply (no mutation)
            code_p, plan_out = _run_cli(
                [
                    "reply",
                    "--url",
                    self.MR_URL,
                    "--discussion-id",
                    "disc-bot-1",
                    "--body",
                    "Bounded to 30s timeout.",
                    "--plan",
                    "--state-dir",
                    state_dir,
                    "--log-file",
                    log_file,
                ],
                client=client,
            )
            self.assertEqual(code_p, 0)
            self.assertTrue(plan_out["planned"])
            self.assertEqual(len(fake.discussions[0]["notes"]), 3)

            # Real reply -> verified via readback
            code_r, rep_out = _run_cli(
                [
                    "reply",
                    "--url",
                    self.MR_URL,
                    "--discussion-id",
                    "disc-bot-1",
                    "--body",
                    "Bounded to 30s timeout.",
                    "--op-id",
                    "op-slice1-reply",
                    "--state-dir",
                    state_dir,
                    "--log-file",
                    log_file,
                ],
                client=client,
            )
            self.assertEqual(code_r, 0)
            self.assertTrue(rep_out["ok"])
            self.assertTrue(rep_out["verified"])
            self.assertEqual(rep_out["note_id"], 901)
            self.assertEqual(rep_out["note_url"], f"{self.MR_URL}#note_901")
            self.assertEqual(rep_out["author"], "agent-bot")

            # Verify JSONL log exists and recorded ok events without secrets
            lines = Path(log_file).read_text(encoding="utf-8").strip().splitlines()
            self.assertGreaterEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[-1])["op_id"], "op-slice1-reply")

    def test_reply_blocks_resolved_and_reconciles_interruption_without_duplicate(self) -> None:
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = str(Path(tmp) / "state")
            log_file = str(Path(tmp) / "events.jsonl")

            # Resolved thread blocks cleanly with reopen hint
            code_res, res_out = _run_cli(
                ["reply", "--url", self.MR_URL, "--discussion-id", "disc-resolved-2", "--body", "Followup", "--state-dir", state_dir, "--log-file", log_file],
                client=client,
            )
            self.assertEqual(code_res, 1)
            self.assertEqual(res_out["error"]["code"], "discussion_resolved")
            self.assertEqual(res_out["next_actions"][0]["kind"], "resolve")

            # Simulate interruption right after POST landed on GitLab
            fake.fail_after_post = True
            code_fail, fail_out = _run_cli(
                [
                    "reply",
                    "--url",
                    self.MR_URL,
                    "--discussion-id",
                    "disc-bot-1",
                    "--body",
                    "Recovered answer.",
                    "--op-id",
                    "op-interrupted-1",
                    "--state-dir",
                    state_dir,
                    "--log-file",
                    log_file,
                ],
                client=client,
            )
            self.assertEqual(code_fail, 5)

            # Now resume by op-id: must find the already-landed note 901 WITHOUT calling POST again
            post_calls_before = sum(1 for c in fake.calls if c["method"] == "POST")
            fake.fail_after_post = False
            code_rec, rec_out = _run_cli(
                ["resume", "--op-id", "op-interrupted-1", "--state-dir", state_dir, "--log-file", log_file],
                client=client,
            )
            post_calls_after = sum(1 for c in fake.calls if c["method"] == "POST")
            self.assertEqual(code_rec, 0)
            self.assertTrue(rec_out["verified"])
            self.assertTrue(rec_out["reconciled"])
            self.assertEqual(rec_out["note_id"], 901)
            self.assertEqual(rec_out["note_url"], f"{self.MR_URL}#note_901")
            self.assertEqual(post_calls_after, post_calls_before)

    def test_incomplete_pagination_returns_exit_6_and_chunks_work(self) -> None:
        fake = FakeGitLabAPI()
        fake.force_partial_pagination = True
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            chunk_dir = str(Path(tmp) / "chunks")
            state_dir = str(Path(tmp) / "state")
            log_file = str(Path(tmp) / "events.jsonl")
            code, out = _run_cli(
                ["discussions", "--url", self.MR_URL, "--chunk-dir", chunk_dir, "--state-dir", state_dir, "--log-file", log_file],
                client=client,
            )
            self.assertEqual(code, 6)
            self.assertFalse(out["completeness"]["comprehensive"])
            handle = out["chunks"]["handle"]
            total = out["chunks"]["total_chunks"]
            self.assertGreaterEqual(total, 1)

            c_code, c_out = _run_cli(["read-chunk", "--handle", handle, "--chunk", "1", "--chunk-dir", chunk_dir, "--state-dir", state_dir, "--log-file", log_file])
            self.assertEqual(c_code, 0)
            self.assertGreater(len(c_out["data"]), 0)

    def test_signed_lan_bridge_staging_and_same_id_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = root / "queue"
            (queue / "jobs").mkdir(parents=True)
            (queue / "results").mkdir(parents=True)
            key_file = root / "secret.key"
            key = os.urandom(32)
            key_file.write_bytes(key)
            shared_dell = root / "shared_dell"
            shared_lenovo = root / "shared_lenovo"
            shared_dell.mkdir()
            shared_lenovo.mkdir()
            state_dir = root / "state"
            log_file = root / "events.jsonl"
            lenovo_checkout = str(root / "lenovo_repo")
            lenovo_py = str(root / "lenovo_py.exe")

            # First run submits to bridge and times out while result is not written yet
            code_to, out_to = _run_cli(
                [
                    "reply",
                    "--mode",
                    "bridge",
                    "--url",
                    self.MR_URL,
                    "--discussion-id",
                    "disc-bot-1",
                    "--body",
                    'Line 1 with "quotes" & $var\nLine 2',
                    "--op-id",
                    "op-bridge-1",
                    "--queue",
                    str(queue),
                    "--key-file",
                    str(key_file),
                    "--lenovo-python",
                    lenovo_py,
                    "--lenovo-checkout",
                    lenovo_checkout,
                    "--shared-dell-dir",
                    str(shared_dell),
                    "--shared-lenovo-dir",
                    str(shared_lenovo),
                    "--state-dir",
                    str(state_dir),
                    "--log-file",
                    str(log_file),
                    "--wait",
                    "0.05",
                    "--poll",
                    "0.01",
                ]
            )
            self.assertEqual(code_to, 3)
            self.assertEqual(out_to["error"]["code"], "bridge_fetch_timeout")

            # Verify exactly ONE signed job exists and free-text was staged cleanly into shared dir (not inline)
            job_files = list((queue / "jobs").glob("*.json"))
            self.assertEqual(len(job_files), 1)
            job_id = job_files[0].stem
            sealed_job = bridge.open_envelope(job_files[0].read_bytes(), key, "job", job_id)
            self.assertEqual(sealed_job["dialect"], "powershell")
            self.assertIn("--body-file", sealed_job["command"])
            self.assertNotIn("Line 2", sealed_job["command"])
            staged = list((shared_dell / "t-gitlab-staging").glob("t-gitlab-op-bridge-1-body-*.txt"))
            self.assertEqual(len(staged), 1)
            self.assertIn('Line 1 with "quotes"', staged[0].read_text(encoding="utf-8"))

            # Worker publishes sealed receipt for job_id; Dell resumes same op-id -> gets verified receipt, still only 1 job submitted
            worker_receipt = {
                "schema": "t-gitlab/1",
                "ok": True,
                "verified": True,
                "command": "reply",
                "mr_url": self.MR_URL,
                "discussion_id": "disc-bot-1",
                "note_id": 777,
                "author": "agent-bot",
                "next_actions": [],
            }
            res_payload = bridge.build_result_payload(job_id, "completed", exit_code=0, stdout=json.dumps(worker_receipt))
            bridge.publish(str(queue / "results"), job_id, bridge.seal(res_payload, key))

            code_res, out_res = _run_cli(
                [
                    "resume",
                    "--op-id",
                    "op-bridge-1",
                    "--queue",
                    str(queue),
                    "--key-file",
                    str(key_file),
                    "--lenovo-python",
                    lenovo_py,
                    "--lenovo-checkout",
                    lenovo_checkout,
                    "--state-dir",
                    str(state_dir),
                    "--log-file",
                    str(log_file),
                    "--wait",
                    "1.0",
                    "--poll",
                    "0.01",
                ]
            )
            self.assertEqual(code_res, 0)
            self.assertTrue(out_res["ok"])
            self.assertEqual(out_res["note_id"], 777)
            self.assertEqual(len(list((queue / "jobs").glob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
