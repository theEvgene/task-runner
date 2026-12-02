"""Verify reply note identities on write and recovery."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.gitlab_client import GitLabClient  # noqa: E402
from t_gitlab.core_reconcile import reconcile_mutation_readback  # noqa: E402
from t_gitlab.core_write import reply_discussion  # noqa: E402
from t_gitlab.models import EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.state import StateStore  # noqa: E402
from test_slice_discussions_reply import FakeGitLabAPI, _run_cli


class ReplyNoteIdTests(unittest.TestCase):
    MR_URL = "https://gitlab.corp.internal/platform/task-runner/-/merge_requests/88"

    def test_completed_legacy_reply_replays_without_gitlab_calls(self) -> None:
        fake = FakeGitLabAPI()
        client = GitLabClient(runner=fake)
        with tempfile.TemporaryDirectory() as tmp:
            common = ["--op-id", "old-reply", "--state-dir", tmp, "--log-file", str(Path(tmp) / "log")]
            reply = ["reply", "--url", self.MR_URL, "--discussion-id", "disc-bot-1", "--body", "done"]
            code, result = _run_cli(reply + common, client)
            self.assertEqual(code, 0)
            del result["note_url"]
            StateStore(tmp).upsert_operation("old-reply", {"result": result})
            previous_calls = len(fake.calls)
            for args in (["resume"], reply):
                code, replay = _run_cli(args + common, client)
                self.assertEqual(code, 0)
                self.assertEqual(replay["note_url"], f"{self.MR_URL}#note_901")
                self.assertEqual(len(fake.calls), previous_calls)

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
