"""Offline approval operation contract without the full CLI/bridge stack."""

from contextlib import ExitStack
from email.message import Message
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import core_approval
from t_gitlab.core_approval import approve_mr, reconcile_approval
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError

HEAD = "a" * 40
OTHER = "b" * 40
HOST = "gitlab.tcsbank.ru"
URL = f"https://{HOST}/team/app/-/merge_requests/12"
UNSUPPORTED_URL = "https://gitlab.example/team/app/-/merge_requests/12"
MR = "/projects/team%2Fapp/merge_requests/12"
PARAMS = {"url": URL, "expected_sha": HEAD}
PROJECT = "team%2Fapp"
ALICE_ID = "11111111-1111-4111-8111-111111111111"
BOB_ID = "22222222-2222-4222-8222-222222222222"


class FakeClient:
    def __init__(self):
        self.events = []
        self.head = HEAD
        self.actor = "alice"
        self.approvals = []
        self.post_adds = ("alice", ALICE_ID)
        self.mr_payload = None
        self.resolve_error = None
        self.post_error = None

    def get(self, host, path):
        self.events.append(("get", host, path))
        if path == "/user":
            return {"id": 8, "username": self.actor}
        if path == MR:
            if self.mr_payload is not None:
                return dict(self.mr_payload, sha=self.head)
            return {"sha": self.head}
        if path == f"{MR}/status_checks":
            return []
        raise AssertionError(f"Unexpected GET: {path}")

    def _run_subprocess(self, argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout="synthetic-token", stderr="")

    def post(self, host, path, body):
        self.events.append(("native-post", host, path, body))
        raise AssertionError("Corporate approval must never use native GitLab POST")

    def resolve(self, client, actor, project, iid, sha):
        self.events.append(("resolve", actor, project, iid, sha))
        if self.resolve_error is not None:
            raise self.resolve_error
        assert client is self and actor == self.actor and (project, iid, sha) == (PROJECT, 12, HEAD)
        return ALICE_ID if actor == "alice" else BOB_ID

    def post_approval(self, client, project, iid, sha, actor_id):
        self.events.append(("post_approval", project, iid, sha, actor_id))
        if self.post_error is not None:
            raise self.post_error
        if self.post_adds is not None and self.post_adds not in self.approvals:
            self.approvals.append(self.post_adds)
        return {"created": True, "http_status": 201}

    def snapshot(self, client, project, iid, sha):
        self.events.append(("snapshot", project, iid, sha))
        assert client is self and (project, iid, sha) == (PROJECT, 12, HEAD)
        if self.head != sha:
            raise TGitlabError("devplatform_head_mismatch", "DevPlatform snapshot does not match expected HEAD")
        return {"approved_by": [{"user": {"id": uid, "username": name}} for name, uid in self.approvals]}


class FixtureOpener:
    def __init__(self, payload):
        self.payload = payload
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        response = io.BytesIO(json.dumps(self.payload).encode("utf-8"))
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        response.headers["X-Request-ID"] = "fixture-read"
        return response


class FlowPatches:
    def __init__(self, client):
        self.client = client
        self.stack = ExitStack()

    def __enter__(self):
        read = patch("t_gitlab.devplatform.read_devplatform", side_effect=self.client.snapshot)
        resolve = patch("t_gitlab.devplatform.resolve_actor_id", side_effect=self.client.resolve)
        post = patch("t_gitlab.devplatform.post_approval", side_effect=self.client.post_approval)
        self.stack.enter_context(read)
        self.stack.enter_context(resolve)
        self.stack.enter_context(post)
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)


class ApprovalFlowTests(unittest.TestCase):
    def capture_binding(self, client):
        captured = []
        client.post_adds = None
        with FlowPatches(client):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD,
                           on_before_post=lambda binding: captured.append(binding) or client.events.append(("persist", binding)))
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_plan_is_offline(self):
        client = FakeClient()
        with FlowPatches(client):
            result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                      plan_only=True, on_before_post=lambda _: self.fail("persisted"))
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["planned"])
        self.assertTrue(result["endpoint"].endswith("/tenants/team/repositories/app/merge-requests/12/approvals"))
        self.assertNotIn("native", result["endpoint"])
        self.assertEqual(client.events, [])

    def test_unsupported_hosts_blocked_for_plan_approve_and_recovery(self):
        client = FakeClient()
        with FlowPatches(client):
            for plan_only in (True, False):
                with self.assertRaises(TGitlabError) as caught:
                    approve_mr(client, mr_url=UNSUPPORTED_URL, expected_sha=HEAD, plan_only=plan_only)
                self.assertEqual(caught.exception.code, "devplatform_host_unsupported")
            with self.assertRaises(TGitlabError) as caught:
                reconcile_approval(
                    client,
                    params={"url": UNSUPPORTED_URL, "expected_sha": HEAD},
                    pre_write={"approval_actor": "alice", "approval_actor_id": ALICE_ID, "approval_sha": HEAD},
                    op_id="op123",
                )
            self.assertEqual(caught.exception.code, "devplatform_host_unsupported")
        self.assertEqual(client.events, [])

    def test_persist_before_devplatform_post_and_verify_exact_identity_and_head(self):
        client = FakeClient()
        binding = []
        with FlowPatches(client):
            result, code = approve_mr(
                client, mr_url=URL, expected_sha=HEAD,
                on_before_post=lambda value: (binding.append(value), client.events.append(("persist", value))),
            )
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["account"], "alice")
        self.assertEqual(result["account_id"], ALICE_ID)
        self.assertTrue(result["verified"])
        self.assertEqual(len(binding), 1)
        self.assertEqual(binding[0]["approval_actor"], "alice")
        self.assertEqual(binding[0]["approval_actor_id"], ALICE_ID)
        self.assertEqual(binding[0]["approval_sha"], HEAD)
        self.assertIn(ALICE_ID, binding[0].values())
        events = client.events
        self.assertIn(("get", HOST, "/user"), events)
        self.assertIn(("get", HOST, MR), events)
        self.assertIn(("resolve", "alice", PROJECT, 12, HEAD), events)
        self.assertIn(("persist", binding[0]), events)
        self.assertIn(("post_approval", PROJECT, 12, HEAD, ALICE_ID), events)
        snapshot_indexes = [i for i, event in enumerate(events) if event == ("snapshot", PROJECT, 12, HEAD)]
        self.assertEqual(len(snapshot_indexes), 2)
        self.assertEqual(
            events[-3:],
            [("snapshot", PROJECT, 12, HEAD), ("get", HOST, MR), ("get", HOST, f"{MR}/status_checks")],
        )
        self.assertLess(events.index(("get", HOST, "/user")), events.index(("persist", binding[0])))
        self.assertLess(events.index(("get", HOST, MR)), events.index(("persist", binding[0])))
        self.assertLess(events.index(("resolve", "alice", PROJECT, 12, HEAD)), snapshot_indexes[0])
        self.assertLess(snapshot_indexes[0], events.index(("persist", binding[0])))
        self.assertLess(events.index(("persist", binding[0])), events.index(("post_approval", PROJECT, 12, HEAD, ALICE_ID)))
        self.assertLess(events.index(("post_approval", PROJECT, 12, HEAD, ALICE_ID)), snapshot_indexes[1])
        self.assertEqual(snapshot_indexes[1], len(events) - 3)
        self.assertFalse(any(event[0] == "native-post" for event in events))

    def test_actor_resolution_failure_never_persists_or_posts(self):
        client = FakeClient()
        client.resolve_error = TGitlabError("devplatform_contract", "Conflicting DevPlatform user UUIDs", exit_code=1)
        with FlowPatches(client):
            with self.assertRaises(TGitlabError):
                approve_mr(client, mr_url=URL, expected_sha=HEAD,
                           on_before_post=lambda _: self.fail("must not persist unresolved actor"))
        self.assertFalse(any(event[0] in ("persist", "post_approval", "native-post", "snapshot") for event in client.events))

    def test_post_failure_never_retries_or_falls_back_to_native(self):
        client = FakeClient()
        client.post_error = TGitlabError("devplatform_mutation_unknown", "DevPlatform approval POST failed", exit_code=EXIT_UNKNOWN_MUTATION)
        with FlowPatches(client):
            with self.assertRaises(TGitlabError):
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(sum(event[0] == "post_approval" for event in client.events), 1)
        self.assertFalse(any(event[0] == "native-post" for event in client.events))

    def test_preexisting_exact_approval_skips_persist_and_post(self):
        client = FakeClient()
        client.approvals = [("alice", ALICE_ID)]
        with FlowPatches(client):
            result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                      on_before_post=lambda _: self.fail("already approved"))
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["verified"])
        self.assertFalse(any(event[0] in ("persist", "post_approval", "native-post") for event in client.events))
        self.assertEqual(sum(event[0] == "snapshot" for event in client.events), 2)

    def test_wrong_reviewer_after_post_is_unknown(self):
        client = FakeClient()
        client.post_adds = ("bob", BOB_ID)
        with FlowPatches(client):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(sum(event[0] == "post_approval" for event in client.events), 1)
        self.assertFalse(any(event[0] == "native-post" for event in client.events))

    def test_matching_username_with_wrong_uuid_is_not_confirmation(self):
        client = FakeClient()
        client.post_adds = ("alice", BOB_ID)
        with FlowPatches(client):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(sum(event[0] == "post_approval" for event in client.events), 1)

    def test_native_gitlab_approved_by_does_not_satisfy_corporate_readback(self):
        client = FakeClient()
        client.post_adds = None
        client.mr_payload = {"approved_by": [{"user": {"id": 8, "username": "alice"}}]}
        with FlowPatches(client):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(sum(event[0] == "post_approval" for event in client.events), 1)

    def test_resume_uses_bound_actor_and_uuid_even_after_profile_change(self):
        client = FakeClient()
        binding = self.capture_binding(client)
        client.events.clear()
        client.actor = "bob"
        with FlowPatches(client):
            client.approvals = [("bob", BOB_ID)]
            result, code = reconcile_approval(client, params=PARAMS, pre_write=binding, op_id="op123")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertIsNone(result["applied"])
            client.approvals = [("alice", BOB_ID)]
            result, code = reconcile_approval(client, params=PARAMS, pre_write=binding, op_id="op123")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertIsNone(result["applied"])
            client.approvals = [("alice", ALICE_ID)]
            result, code = reconcile_approval(client, params=PARAMS, pre_write=binding, op_id="op123")
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(result["account"], "alice")
        self.assertEqual(result["account_id"], ALICE_ID)
        self.assertFalse(any(event[0] in ("post_approval", "native-post") for event in client.events))
        self.assertFalse(any(event[:3] == ("get", HOST, "/user") for event in client.events))

    def test_resume_missing_identity_never_reads_or_writes(self):
        client = FakeClient()
        for pre_write in ({}, {"approval_actor": "alice", "approval_sha": HEAD}):
            client.events.clear()
            result, code = reconcile_approval(client, params=PARAMS, pre_write=pre_write, op_id="op123")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["error"]["code"], "approve_identity_unavailable")
            self.assertIsNone(result["applied"])
            self.assertEqual(client.events, [])

    def test_resume_changed_head_stays_unknown(self):
        client = FakeClient()
        binding = self.capture_binding(client)
        client.events.clear()
        client.head = OTHER
        with FlowPatches(client):
            result, code = reconcile_approval(client, params=PARAMS, pre_write=binding, op_id="op123")
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(result["error"]["details"]["reason"], "devplatform_head_mismatch")
        self.assertIsNone(result["applied"])
        self.assertFalse(any(event[0] in ("post_approval", "native-post") for event in client.events))

    def test_reconcile_does_not_borrow_uuid_from_old_sha_approval(self):
        client = FakeClient()
        payload = {
            "kind": "MergeRequest",
            "attributes": {
                "lastCommitSha": HEAD,
                "approvals": {
                    "kind": "Collection",
                    "contents": [
                        {
                            "kind": "Approval",
                            "attributes": {
                                "sha": HEAD,
                                "user": {
                                    "kind": "User",
                                    "attributes": {"preferredUsername": "alice"},
                                },
                            },
                        },
                        {
                            "kind": "Approval",
                            "attributes": {
                                "sha": OTHER,
                                "user": {
                                    "kind": "User",
                                    "attributes": {"preferredUsername": "alice", "id": ALICE_ID},
                                },
                            },
                        },
                    ],
                },
            },
        }
        opener = FixtureOpener(payload)
        binding = {"approval_actor": "alice", "approval_actor_id": ALICE_ID, "approval_sha": HEAD}
        with patch("t_gitlab.devplatform.build_opener", return_value=opener), \
                patch("t_gitlab.devplatform.post_approval", side_effect=AssertionError("POST forbidden")):
            result, code = reconcile_approval(client, params=PARAMS, pre_write=binding, op_id="op253")
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(result["error"]["code"], "approve_readback_missing")
        self.assertIsNone(result["applied"])
        self.assertEqual(client.events, [("get", HOST, MR)])
        self.assertFalse(any(event[0] in ("post_approval", "native-post") for event in client.events))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(opener.requests[0].get_method(), "GET")


if __name__ == "__main__":
    unittest.main()
