"""Offline contracts for DevPlatform approval transport, identity, and recovery."""

import io
import json
from email.message import Message
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab import devplatform as dp
from t_gitlab.core_approval import approve_mr, reconcile_approval
from t_gitlab.models import EXIT_OK, EXIT_UNKNOWN_MUTATION, TGitlabError

HEAD = "a" * 40
OLD = "b" * 40
ACTOR_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
HOST = "gitlab.tcsbank.ru"
URL = f"https://{HOST}/team/app/-/merge_requests/12"
MR = "/projects/team%2Fapp/merge_requests/12"


def user_entry(name, uid=ACTOR_ID, sha=HEAD):
    return {"kind": "Approval", "attributes": {
        "sha": sha,
        "user": {"kind": "User", "attributes": {"id": uid, "preferredUsername": name}},
    }}


def snapshot(*entries, head=HEAD):
    return {"kind": "MergeRequest", "attributes": {
        "lastCommitSha": head,
        "approvals": {"kind": "Collection", "contents": list(entries)},
    }}


class Spirit:
    def __init__(self):
        self.calls = []

    def _run_subprocess(self, argv, **kwargs):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="synthetic-token-" + str(len(self.calls)), stderr="")

    def get(self, *args):
        raise AssertionError("must not use GitLab client get")

    def post(self, *args):
        raise AssertionError("must never native POST an approval")


class Response(io.BytesIO):
    def __init__(self, value, status=200, content_type="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        super().__init__(body)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        self.headers["X-Request-ID"] = "fixture-id"


class Opener:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return value


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError("https://example.invalid", code, "synthetic-token-1", headers, io.BytesIO())


class DevPlatformWriteTests(unittest.TestCase):
    def assert_code(self, code, fn, *, exit_code=None):
        with self.assertRaises(TGitlabError) as caught:
            fn()
        self.assertEqual(caught.exception.code, code)
        if exit_code is not None:
            self.assertEqual(caught.exception.exit_code, exit_code)
        self.assertNotIn("synthetic-token", str(caught.exception))
        return caught.exception

    def test_read_projects_uuid_and_username_for_current_sha_only(self):
        opener = Opener(Response(snapshot(user_entry("old", OTHER_ID, OLD), user_entry("alice"),
                                           user_entry("alice"), user_entry("bob", OTHER_ID))))
        result = dp.read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=opener)
        self.assertEqual(result["approved_by"], [
            {"user": {"id": ACTOR_ID, "username": "alice"}},
            {"user": {"id": OTHER_ID, "username": "bob"}},
        ])
        self.assertEqual(result["request_id"], "fixture-id")
        request = opener.requests[0]
        self.assertEqual(request.full_url, dp.approval_url("team%2Fapp", 12))
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token-1")
        self.assertNotIn("synthetic-token", request.full_url)
        self.assertEqual(dp.parse_snapshot(snapshot(user_entry("alice"), user_entry("alice")), HEAD), ["alice"])

    def test_read_rejects_missing_or_malformed_uuid_and_wrong_head(self):
        missing = {"kind": "Approval", "attributes": {"sha": HEAD, "user": {"kind": "User", "attributes": {"preferredUsername": "alice"}}}}
        malformed = {"kind": "Approval", "attributes": {"sha": HEAD, "user": {"kind": "User", "attributes": {"id": "not-a-uuid", "preferredUsername": "alice"}}}}
        for entry in (missing, malformed):
            self.assert_code("devplatform_contract", lambda e=entry: dp.parse_snapshot(snapshot(e), HEAD))
        self.assert_code("devplatform_head_mismatch", lambda: dp.parse_snapshot(snapshot(head=OLD), HEAD))

    def test_resolve_actor_id_confirms_active_username_and_uuid(self):
        opener = Opener(Response({"kind": "User", "attributes": {"id": ACTOR_ID.upper(), "preferredUsername": "alice"}}))
        self.assertEqual(dp.resolve_actor_id(Spirit(), "alice", opener=opener), ACTOR_ID)
        request = opener.requests[0]
        self.assertEqual(request.full_url, dp.USERS_ME_URL)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token-1")
        self.assertNotIn("synthetic-token", request.full_url)

    def test_resolve_rejects_mismatch_malformed_or_empty_actor(self):
        self.assert_code("approve_identity_unavailable",
                         lambda: dp.resolve_actor_id(Spirit(), "", opener=Opener()))
        opener = Opener(Response({"kind": "User", "attributes": {"id": ACTOR_ID, "preferredUsername": "bob"}}))
        self.assert_code("approve_identity_unavailable", lambda: dp.resolve_actor_id(Spirit(), "alice", opener=opener))
        opener = Opener(Response({"kind": "User", "attributes": {"id": "bad", "preferredUsername": "alice"}}))
        self.assert_code("devplatform_contract", lambda: dp.resolve_actor_id(Spirit(), "alice", opener=opener))

    def test_post_approval_uses_exact_spirit_spirit_request(self):
        cli = Spirit()
        opener = Opener(Response({}, status=201))
        result = dp.post_approval(cli, "team%2Fapp", 12, HEAD, ACTOR_ID, opener=opener)
        self.assertTrue(result["created"])
        self.assertEqual(result["http_status"], 201)
        self.assertEqual([x[-1] for x in cli.calls], ["print-token"])
        self.assertEqual(len(opener.requests), 1)
        request = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, dp.approval_url("team%2Fapp", 12) + "/approvals")
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token-1")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {
            "kind": "Approval",
            "attributes": {
                "sha": HEAD,
                "user": {"kind": "Reference", "resourceKind": "User",
                         "identifier": {"name": "id", "value": ACTOR_ID}},
            },
        })
        self.assertNotIn("synthetic-token", request.data.decode())
        self.assertNotIn("synthetic-token", request.full_url)

    def test_post_401_refreshes_once_and_second_401_is_auth(self):
        cli = Spirit()
        opener = Opener(http_error(401), Response({}, status=201))
        dp.post_approval(cli, "team%2Fapp", 12, HEAD, ACTOR_ID, opener=opener)
        self.assertEqual([x[-1] for x in cli.calls], ["print-token", "refresh-token", "print-token"])
        self.assertEqual([r.get_header("Authorization") for r in opener.requests],
                         ["Bearer synthetic-token-1", "Bearer synthetic-token-3"])
        self.assertEqual(opener.requests[0].data, opener.requests[1].data)
        cli = Spirit()
        opener = Opener(http_error(401), http_error(401))
        self.assert_code("devplatform_auth", lambda: dp.post_approval(cli, "team%2Fapp", 12, HEAD, ACTOR_ID, opener=opener))
        self.assertEqual(len(opener.requests), 2)

    def test_post_terminal_and_uncertain_failures_never_retry(self):
        cases = [
            (http_error(403), "devplatform_forbidden", 1),
            (http_error(422), "devplatform_http", 1),
            (http_error(429), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (http_error(409), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (http_error(500), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (http_error(503), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (http_error(302), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (Response({}, status=200), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (URLError("socket reset synthetic-token-1"), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
            (TimeoutError("synthetic-token-1"), "devplatform_mutation_unknown", EXIT_UNKNOWN_MUTATION),
        ]
        for failure, code, exit_code in cases:
            opener = Opener(failure)
            self.assert_code(code, lambda o=opener: dp.post_approval(Spirit(), "team%2Fapp", 12, HEAD, ACTOR_ID, opener=o), exit_code=exit_code)
            self.assertEqual(len(opener.requests), 1)

    def test_post_validates_inputs_before_any_request(self):
        for kwargs, code in [
            ({"project": "a%2Fb%2Fc", "iid": 12, "sha": HEAD, "actor_id": ACTOR_ID}, "devplatform_project_unsupported"),
            ({"project": "team%2Fapp", "iid": 0, "sha": HEAD, "actor_id": ACTOR_ID}, "devplatform_invalid_iid"),
            ({"project": "team%2Fapp", "iid": 12, "sha": "short", "actor_id": ACTOR_ID}, "devplatform_head_missing"),
            ({"project": "team%2Fapp", "iid": 12, "sha": HEAD, "actor_id": "not-a-uuid"}, "approve_identity_unavailable"),
        ]:
            cli, opener = Spirit(), Opener()
            self.assert_code(code, lambda k=kwargs, c=cli, o=opener: dp.post_approval(c, k["project"], k["iid"], k["sha"], k["actor_id"], opener=o))
            self.assertEqual(cli.calls, [])
            self.assertEqual(opener.requests, [])

    def test_original_identity_requires_bound_uuid_and_sha(self):
        record = {"approval_actor": "alice", "approval_actor_id": ACTOR_ID.upper(), "approval_sha": HEAD}
        self.assertEqual(dp.original_approval_identity(record, HEAD), ("alice", ACTOR_ID))
        for bad in ({}, {"approval_actor": "alice", "approval_sha": HEAD},
                    {"approval_actor": "alice", "approval_actor_id": "bad", "approval_sha": HEAD},
                    {"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": OLD}):
            self.assert_code("approve_identity_unavailable", lambda r=bad: dp.original_approval_identity(r, HEAD))

    def test_verify_requires_username_and_uuid_and_rechecks_gitlab_head(self):
        class Client:
            def __init__(self, sha):
                self.sha, self.paths = sha, []

            def get(self, host, path):
                self.paths.append((host, path))
                return {"sha": self.sha}

        approved = {"approved_by": [{"user": {"id": ACTOR_ID, "username": "alice"}}], "source": "devplatform", "sha": HEAD}
        client = Client(HEAD)
        with patch("t_gitlab.devplatform.read_devplatform", return_value=approved):
            self.assertTrue(dp.verify_corporate_approval(client, HOST, "team%2Fapp", 12, HEAD, "alice", ACTOR_ID))
            self.assertFalse(dp.verify_corporate_approval(client, HOST, "team%2Fapp", 12, HEAD, "alice", OTHER_ID))
            self.assertFalse(dp.verify_corporate_approval(client, HOST, "team%2Fapp", 12, HEAD, "bob", ACTOR_ID))
        self.assertEqual(client.paths, [(HOST, MR)] * 3)
        for sha in (OLD, None):
            with patch("t_gitlab.devplatform.read_devplatform", return_value=approved):
                self.assert_code("devplatform_head_mismatch",
                                 lambda: dp.verify_corporate_approval(Client(sha), HOST, "team%2Fapp", 12, HEAD, "alice", ACTOR_ID))


class CorporateApprovalFlowTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.events = []
            self.head = HEAD
            self.actor = "alice"
            self.approved = []

        def get(self, host, path):
            self.events.append(("get", host, path))
            if path == "/user":
                return {"id": 8, "username": self.actor}
            if path == MR:
                return {"sha": self.head}
            raise AssertionError(f"Unexpected GET: {path}")

        def post(self, host, path, body):
            raise AssertionError("Corporate approve must never call native GitLab POST")

        def snapshot(self, client, project, iid, sha):
            self.events.append(("snapshot", project, iid, sha))
            assert client is self and (project, iid, sha) == ("team%2Fapp", 12, HEAD)
            return {"approved_by": [{"user": {"id": uid, "username": name}} for name, uid in self.approved],
                    "source": "devplatform", "sha": HEAD}

    def test_approve_is_idempotent_on_verified_identity_and_posts_once_otherwise(self):
        client = self.Client()

        def post_approval(c, project, iid, sha, actor_id):
            client.events.append(("post_approval", project, iid, sha, actor_id))
            assert (c, project, iid, sha, actor_id) == (client, "team%2Fapp", 12, HEAD, ACTOR_ID)
            client.approved = [("alice", ACTOR_ID)]

        with patch("t_gitlab.devplatform.resolve_actor_id", return_value=ACTOR_ID), \
                patch("t_gitlab.devplatform.post_approval", side_effect=post_approval) as post, \
                patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            result, code = approve_mr(
                client, mr_url=URL, expected_sha=HEAD,
                on_before_post=lambda binding: client.events.append(("persist", binding)),
            )
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(result["account_id"], ACTOR_ID)
            self.assertEqual(client.events, [
                ("get", HOST, "/user"), ("get", HOST, MR), ("snapshot", "team%2Fapp", 12, HEAD),
                ("persist", {"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": HEAD}),
                ("post_approval", "team%2Fapp", 12, HEAD, ACTOR_ID),
                ("snapshot", "team%2Fapp", 12, HEAD), ("get", HOST, MR),
            ])
            self.assertEqual(post.call_count, 1)
            client.events.clear()
            again, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                     on_before_post=lambda _: self.fail("must not persist repeat"))
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(post.call_count, 1)
            self.assertNotIn("post", [event[0] for event in client.events])
            self.assertEqual([event[0] for event in client.events],
                             ["get", "get", "snapshot", "snapshot", "get"])

    def test_201_without_devplatform_readback_or_uncertain_post_is_unknown(self):
        client = self.Client()
        with patch("t_gitlab.devplatform.resolve_actor_id", return_value=ACTOR_ID), \
                patch("t_gitlab.devplatform.post_approval", return_value={"created": True, "http_status": 201}) as post, \
                patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.code, "approve_readback_missing")
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(post.call_count, 1)

        client = self.Client()
        failure = TGitlabError("devplatform_mutation_unknown", "outcome uncertain", exit_code=EXIT_UNKNOWN_MUTATION)
        with patch("t_gitlab.devplatform.resolve_actor_id", return_value=ACTOR_ID), \
                patch("t_gitlab.devplatform.post_approval", side_effect=failure) as post, \
                patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
        self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(post.call_count, 1)
        self.assertEqual([event[0] for event in client.events], ["get", "get", "snapshot"])

    def test_recovery_requires_bound_username_and_uuid_without_posting(self):
        client = self.Client()
        binding = {"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": HEAD}
        params = {"url": URL, "expected_sha": HEAD}
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot):
            result, code = reconcile_approval(client, params=params, pre_write={}, op_id="op-1")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["error"]["code"], "approve_identity_unavailable")
            self.assertEqual(client.events, [])

            client.approved = [("alice", OTHER_ID)]
            result, code = reconcile_approval(client, params=params, pre_write=binding, op_id="op-1")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["error"]["code"], "approve_readback_missing")
            self.assertIsNone(result["applied"])

            client.approved = [("alice", ACTOR_ID)]
            result, code = reconcile_approval(client, params=params, pre_write=binding, op_id="op-1")
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(result["account"], "alice")
            self.assertEqual(result["account_id"], ACTOR_ID)

            client.head = OLD
            result, code = reconcile_approval(client, params=params, pre_write=binding, op_id="op-1")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["error"]["details"]["reason"], "devplatform_head_mismatch")
        self.assertFalse(any(event[0] == "post" or event[-1] == "/user" for event in client.events))


if __name__ == "__main__":
    unittest.main()
