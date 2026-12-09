"""Offline approval operation contract without the full CLI/bridge stack."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.core_approval import approve_mr, reconcile_approval
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError

HEAD = "a" * 40
OTHER = "b" * 40
HOST = "gitlab.tcsbank.ru"
URL = f"https://{HOST}/team/app/-/merge_requests/12"
MR = "/projects/team%2Fapp/merge_requests/12"
PARAMS = {"url": URL, "expected_sha": HEAD}
BINDING = {"approval_actor": "alice", "approval_sha": HEAD}


class FakeClient:
    def __init__(self):
        self.events = []
        self.head = HEAD
        self.actor = "alice"
        self.names = ["alice"]

    def get(self, host, path):
        self.events.append(("get", host, path))
        if path == "/user":
            return {"id": 8, "username": self.actor}
        if path == MR:
            return {"sha": self.head}
        raise AssertionError(f"Unexpected GET: {path}")

    def post(self, host, path, body):
        self.events.append(("post", host, path, body))
        if path != MR + "/approve" or body != {"sha": HEAD}:
            raise AssertionError("Unexpected mutation")

    def snapshot(self, client, project, iid, sha):
        self.events.append(("snapshot", project, iid, sha))
        assert client is self and (project, iid, sha) == ("team%2Fapp", 12, HEAD)
        return {"approved_by": [{"user": {"username": name}} for name in self.names]}


class ApprovalFlowTests(unittest.TestCase):
    def test_plan_is_offline(self):
        client = FakeClient()
        result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                  plan_only=True, on_before_post=lambda _: self.fail("persisted"))
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["planned"])
        self.assertEqual(client.events, [])

    def test_persist_before_post_and_verify_exact_actor_and_head(self):
        client = FakeClient()
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            result, code = approve_mr(
                client, mr_url=URL, expected_sha=HEAD,
                on_before_post=lambda binding: client.events.append(("persist", binding)))
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["account"], "alice")
        self.assertEqual(client.events, [
            ("get", HOST, "/user"), ("get", HOST, MR),
            ("persist", BINDING), ("post", HOST, MR + "/approve", {"sha": HEAD}),
            ("snapshot", "team%2Fapp", 12, HEAD), ("get", HOST, MR),
        ])

    def test_wrong_reviewer_after_post_is_unknown(self):
        client = FakeClient()
        client.names = ["bob"]
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(sum(event[0] == "post" for event in client.events), 1)

    def test_resume_uses_bound_actor_even_after_profile_change(self):
        client = FakeClient()
        client.actor = "bob"
        client.names = ["bob"]
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            result, code = reconcile_approval(client, params=PARAMS, pre_write=BINDING, op_id="op123")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertIsNone(result["applied"])
            client.names = ["alice"]
            result, code = reconcile_approval(client, params=PARAMS, pre_write=BINDING, op_id="op123")
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["account"], "alice")
        self.assertFalse(any(event[0] == "post" or event[-1] == "/user" for event in client.events))

    def test_resume_missing_identity_never_reads_or_writes(self):
        client = FakeClient()
        result, code = reconcile_approval(client, params=PARAMS, pre_write={}, op_id="op123")
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(result["error"]["code"], "approve_identity_unavailable")
        self.assertIsNone(result["applied"])
        self.assertEqual(client.events, [])

    def test_resume_changed_head_stays_unknown(self):
        client = FakeClient()
        client.head = OTHER
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            result, code = reconcile_approval(client, params=PARAMS, pre_write=BINDING, op_id="op123")
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(result["error"]["details"]["reason"], "devplatform_head_mismatch")
        self.assertIsNone(result["applied"])
        self.assertFalse(any(event[0] == "post" for event in client.events))


if __name__ == "__main__":
    unittest.main()
