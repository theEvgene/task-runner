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
ACTOR_ID = "11111111-1111-4111-8111-111111111111"
OTHER_ID = "22222222-2222-4222-8222-222222222222"
HOST = "gitlab.tcsbank.ru"
URL = f"https://{HOST}/team/app/-/merge_requests/12"
MR = "/projects/team%2Fapp/merge_requests/12"


def user_node(name, uid=None, self_url=None, upper=False):
    attrs = {"preferredUsername": name}
    if uid is not None:
        attrs["id"] = uid.upper() if upper else uid
    node = {"kind": "User", "attributes": attrs}
    if self_url is not None:
        node["self"] = self_url
    return node


def entry(name, uid=ACTOR_ID, sha=HEAD, **kw):
    return {"kind": "Approval", "attributes": {"sha": sha, "user": user_node(name, uid, **kw)}}


def snapshot(*entries, head=HEAD, extra=None):
    attrs = {"lastCommitSha": head, "approvals": {"kind": "Collection", "contents": list(entries)}}
    if extra is not None:
        attrs["related"] = extra
    return {"kind": "MergeRequest", "attributes": attrs}


def pinned(*users, head=HEAD):
    return {"kind": "MergeRequest", "attributes": {"lastCommitSha": head, "related": list(users)}}


def verify(client, actor, uid=None, host=HOST):
    return dp.verify_corporate_approval(client, host, "team%2Fapp", 12, HEAD, actor, uid)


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


def http_error(code):
    return HTTPError("https://example.invalid", code, "synthetic-token-1", Message(), io.BytesIO())


class Base(unittest.TestCase):
    def assert_code(self, code, fn, *, exit_code=None):
        with self.assertRaises(TGitlabError) as caught:
            fn()
        self.assertEqual(caught.exception.code, code)
        if exit_code is not None:
            self.assertEqual(caught.exception.exit_code, exit_code)
        self.assertNotIn("synthetic-token", str(caught.exception))
        return caught.exception


class DevPlatformReadIdentityTests(Base):
    def test_read_projects_ids_for_current_sha_only_and_tolerates_unrelated_missing_id(self):
        opener = Opener(Response(snapshot(
            entry("old", OTHER_ID, OLD), entry("alice"),
            entry("alice", self_url=f"https://devplatform.tcsbank.ru/api/v2/users/{ACTOR_ID.upper()}"),
            entry("bob", None), entry("old-missing", None, OLD),
        )))
        result = dp.read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=opener)
        self.assertEqual(result["approved_by"], [
            {"user": {"id": ACTOR_ID, "username": "alice"}},
            {"user": {"username": "bob"}},
        ])
        self.assertEqual(result["request_id"], "fixture-id")
        request = opener.requests[0]
        self.assertEqual(request.full_url, dp.approval_url("team%2Fapp", 12))
        self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token-1")
        self.assertNotIn("/users/me", request.full_url)
        self.assertEqual(dp.parse_snapshot(snapshot(entry("alice"), entry("alice")), HEAD), ["alice"])

    def test_read_rejects_malformed_approval_shape_and_wrong_head(self):
        for bad in ({}, snapshot({"kind": "Approval", "attributes": {"sha": "bad", "user": user_node("a", ACTOR_ID)}}),
                    snapshot({"kind": "Approval", "attributes": {"sha": HEAD, "user": {"kind": "User", "attributes": {}}}})):
            self.assert_code("devplatform_contract", lambda b=bad: dp.parse_snapshot(b, HEAD))
        self.assert_code("devplatform_head_mismatch", lambda: dp.parse_snapshot(snapshot(head=OLD), HEAD))

    def test_resolve_actor_id_recursively_uses_self_and_attributes_id(self):
        cases = [
            pinned(user_node("alice", self_url=f"https://devplatform.tcsbank.ru/api/v2/users/{ACTOR_ID.upper()}")),
            pinned(user_node("alice", uid=ACTOR_ID)),
            pinned(user_node("alice", uid=ACTOR_ID.lower(), self_url=f"/api/v2/users/{ACTOR_ID}")),
            pinned({"nested": [{"deeper": user_node("alice", self_url=f"/users/{ACTOR_ID}")}]}),
        ]
        for payload in cases:
            opener = Opener(Response(payload))
            self.assertEqual(dp.resolve_actor_id(Spirit(), "alice", "team%2Fapp", 12, HEAD, opener=opener), ACTOR_ID)
            request = opener.requests[0]
            self.assertEqual(request.full_url, dp.approval_url("team%2Fapp", 12))
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-token-1")
            self.assertNotIn("/users/me", request.full_url)
            self.assertNotIn("synthetic-token", request.full_url)

    def test_resolve_actor_id_rejects_conflicts_and_missing_uuid(self):
        conflicting_self = user_node("alice", uid=OTHER_ID, self_url=f"/users/{ACTOR_ID}")
        invalid_self = user_node("alice", self_url="/users/not-a-uuid")
        no_uuid = user_node("alice")
        duplicate_conflict = [user_node("alice", self_url=f"/users/{ACTOR_ID}"), user_node("alice", uid=OTHER_ID)]
        for payload in (pinned(conflicting_self), pinned(invalid_self), pinned(no_uuid), pinned(*duplicate_conflict)):
            self.assert_code("devplatform_contract",
                             lambda p=payload: dp.resolve_actor_id(Spirit(), "alice", "team%2Fapp", 12, HEAD,
                                                                   opener=Opener(Response(p))))
        self.assert_code("approve_identity_unavailable",
                         lambda: dp.resolve_actor_id(Spirit(), "nobody", "team%2Fapp", 12, HEAD,
                                                     opener=Opener(Response(pinned(user_node("alice", uid=ACTOR_ID))))))
        self.assert_code("approve_identity_unavailable",
                         lambda: dp.resolve_actor_id(Spirit(), "", "team%2Fapp", 12, HEAD, opener=Opener()))

    def test_resolve_ignores_unrelated_missing_uuid_and_rejects_wrong_head(self):
        payload = pinned(user_node("bob"), user_node("alice", uid=ACTOR_ID))
        self.assertEqual(dp.resolve_actor_id(Spirit(), "alice", "team%2Fapp", 12, HEAD, opener=Opener(Response(payload))), ACTOR_ID)
        other = pinned(user_node("alice", uid=ACTOR_ID), head=OLD)
        self.assert_code("devplatform_head_mismatch", lambda: dp.resolve_actor_id(Spirit(), "alice", "team%2Fapp", 12, HEAD, opener=Opener(Response(other))))
        opener = Opener()
        self.assert_code("devplatform_head_missing", lambda: dp.resolve_actor_id(Spirit(), "alice", "team%2Fapp", 12, "short", opener=opener))
        self.assertEqual(opener.requests, [])

    def test_verify_requires_uuid_and_uses_same_extraction_on_readback(self):
        class Client:
            def __init__(self, sha=HEAD):
                self.sha, self.paths = sha, []

            def get(self, host, path):
                self.paths.append((host, path))
                return {"sha": self.sha}

        nested = snapshot({"kind": "Approval", "attributes": {"sha": HEAD, "user": user_node(
            "alice", self_url=f"https://devplatform.tcsbank.ru/api/v2/users/{ACTOR_ID}")}},
            extra=[user_node("bob", uid=OTHER_ID)])
        client = Client()
        with patch("t_gitlab.devplatform._get_json", return_value=(nested, "rid")):
            self.assertTrue(verify(client, "alice", ACTOR_ID))
            self.assertFalse(verify(client, "alice", OTHER_ID))
            self.assertFalse(verify(client, "bob", OTHER_ID))
            self.assert_code("approve_identity_unavailable", lambda: verify(client, "alice"))
        self.assertEqual(client.paths, [(HOST, MR)] * 3)
        for extra in (None, [user_node("alice", uid=ACTOR_ID)]):
            payload = snapshot({"kind": "Approval", "attributes": {"sha": HEAD, "user": user_node("alice")}}, extra=extra)
            with patch("t_gitlab.devplatform._get_json", return_value=(payload, "rid")):
                self.assertFalse(verify(Client(), "alice", ACTOR_ID))
        for sha in (OLD, None):
            with patch("t_gitlab.devplatform.read_devplatform", return_value={"approved_by": [{"user": {"id": ACTOR_ID, "username": "alice"}}]}):
                self.assert_code("devplatform_head_mismatch", lambda s=sha: verify(Client(s), "alice", ACTOR_ID))
        with patch("t_gitlab.devplatform._get_json") as get:
            self.assert_code("devplatform_host_unsupported", lambda: verify(Client(), "alice", ACTOR_ID, "gitlab.example"))
        get.assert_not_called()

    def test_old_sha_uuid_does_not_verify_current_approval(self):
        class C:
            def get(self, host, path):
                return {"id": 8, "username": "alice"} if path == "/user" else {"sha": HEAD}
            def post(self, *a): raise AssertionError("native POST")
        p = snapshot(entry("alice", uid=None), entry("alice", sha=OLD))
        with patch("t_gitlab.devplatform._get_json", return_value=(p, "rid")):
            try: self.assertFalse(verify(C(), "alice", ACTOR_ID))
            except TGitlabError: pass
            posted = []
            with patch("t_gitlab.devplatform.post_approval", side_effect=lambda *a, **k: posted.append(a) or {}):
                try: r, _ = approve_mr(C(), mr_url=URL, expected_sha=HEAD)
                except TGitlabError: r = None
                self.assertTrue(r is None or posted)


class DevPlatformWriteTests(Base):
    def test_post_approval_uses_exact_spirit_request(self):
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

    def test_post_never_retries_even_on_401_or_transport_uncertainty(self):
        cases = [
            (http_error(401), "devplatform_auth", None),
            (http_error(403), "devplatform_forbidden", None),
            (http_error(422), "devplatform_http", None),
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
            cli, opener = Spirit(), Opener(failure)
            self.assert_code(code, lambda c=cli, o=opener: dp.post_approval(c, "team%2Fapp", 12, HEAD, ACTOR_ID, opener=o), exit_code=exit_code)
            self.assertEqual([x[-1] for x in cli.calls], ["print-token"])
            self.assertEqual(len(opener.requests), 1)

    def test_post_validates_inputs_before_any_request(self):
        for p, iid, sha, aid, code in [
            ("a%2Fb%2Fc", 12, HEAD, ACTOR_ID, "devplatform_project_unsupported"),
            ("team%2Fapp", 0, HEAD, ACTOR_ID, "devplatform_invalid_iid"),
            ("team%2Fapp", 12, "short", ACTOR_ID, "devplatform_head_missing"),
            ("team%2Fapp", 12, HEAD, "not-a-uuid", "approve_identity_unavailable"),
        ]:
            cli, opener = Spirit(), Opener()
            self.assert_code(code, lambda: dp.post_approval(cli, p, iid, sha, aid, opener=opener))
            self.assertEqual(cli.calls + opener.requests, [])


class CorporateApprovalFlowTests(unittest.TestCase):
    class Client:
        def __init__(self):
            self.events = []
            self.head = HEAD
            self.actor = "alice"
            self.heads = []

        def get(self, host, path):
            self.events.append(("get", host, path))
            if path == "/user":
                return {"id": 8, "username": self.actor}
            if path == MR:
                self.heads.append(self.head)
                return {"sha": self.head}
            raise AssertionError(f"Unexpected GET: {path}")

        def post(self, host, path, body):
            raise AssertionError("Corporate approve must never call native GitLab POST")

        def snapshot(self, client, project, iid, sha):
            self.events.append(("snapshot", project, iid, sha))
            assert client is self and (project, iid, sha) == ("team%2Fapp", 12, HEAD)
            return {"approved_by": [], "source": "devplatform", "sha": HEAD}

    def test_plan_is_offline_and_spirit_only(self):
        client = self.Client()
        result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD, plan_only=True,
                                  on_before_post=lambda _: self.fail("persisted"))
        self.assertEqual(code, EXIT_OK)
        self.assertTrue(result["planned"])
        self.assertEqual(result["endpoint"], f"POST {dp.approval_url('team%2Fapp', 12)}/approvals")
        self.assertNotIn("/approve", result["endpoint"].replace("/approvals", ""))
        self.assertEqual(client.events, [])

    def test_unsupported_hosts_blocked_before_any_io_in_plan_approve_recovery(self):
        client = self.Client()
        other = "https://gitlab.example/team/app/-/merge_requests/12"
        for kwargs in ({"plan_only": True}, {"plan_only": False}):
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=other, expected_sha=HEAD, **kwargs)
            self.assertEqual(caught.exception.code, "devplatform_host_unsupported")
        with self.assertRaises(TGitlabError) as caught:
            reconcile_approval(client, params={"url": other, "expected_sha": HEAD},
                               pre_write={"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": HEAD},
                               op_id="op-1")
        self.assertEqual(caught.exception.code, "devplatform_host_unsupported")
        self.assertEqual(client.events, [])

    def test_corporate_approve_and_repeat_are_bound_and_never_native(self):
        client = self.Client()
        approved = []

        def resolve(c, actor, project, iid, sha):
            client.events.append(("resolve", actor, project, iid, sha))
            assert (c, actor, project, iid, sha) == (client, "alice", "team%2Fapp", 12, HEAD)
            return ACTOR_ID

        def post(c, project, iid, sha, actor_id):
            client.events.append(("post_approval", project, iid, sha, actor_id))
            assert (c, project, iid, sha, actor_id) == (client, "team%2Fapp", 12, HEAD, ACTOR_ID)
            approved.append(ACTOR_ID)

        def read(c, project, iid, sha):
            client.events.append(("snapshot", project, iid, sha))
            return {"approved_by": [{"user": {"id": ACTOR_ID, "username": "alice"}}] if approved else [], "source": "devplatform", "sha": sha}

        def verify(c, h, p, i, s, a, aid, *, output=None):
            client.events.append(("verify", a, aid))
            if isinstance(output, dict):
                output["approvals"] = read(c, p, i, s)
                output["mr"] = {"sha": s}
            return bool(approved)

        with patch("t_gitlab.devplatform.resolve_actor_id", side_effect=resolve), \
                patch("t_gitlab.devplatform.post_approval", side_effect=post) as post_mock, \
                patch("t_gitlab.devplatform.read_devplatform", side_effect=read), \
                patch("t_gitlab.devplatform.verify_corporate_approval", side_effect=verify):
            result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                      on_before_post=lambda b: client.events.append(("persist", b)))
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(result["account_id"], ACTOR_ID)
            self.assertEqual(client.events[:4], [
                ("get", HOST, "/user"), ("get", HOST, MR), ("resolve", "alice", "team%2Fapp", 12, HEAD),
                ("snapshot", "team%2Fapp", 12, HEAD),
            ])
            self.assertIn(("persist", {"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": HEAD}), client.events)
            self.assertEqual(post_mock.call_count, 1)
            client.events.clear()
            result, code = approve_mr(client, mr_url=URL, expected_sha=HEAD,
                                      on_before_post=lambda _: self.fail("must not persist repeat"))
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(post_mock.call_count, 1)
            self.assertNotIn("post_approval", [event[0] for event in client.events])
        self.assertFalse(any(event[0] == "post" for event in client.events))

    def test_201_without_readback_or_uncertain_post_is_unknown(self):
        client = self.Client()
        with patch("t_gitlab.devplatform.resolve_actor_id", return_value=ACTOR_ID), \
                patch("t_gitlab.devplatform.post_approval", return_value={"created": True, "http_status": 201}) as post, \
                patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot), \
                patch("t_gitlab.devplatform.verify_corporate_approval", return_value=False) as verify:
            with self.assertRaises(TGitlabError) as caught:
                approve_mr(client, mr_url=URL, expected_sha=HEAD)
            self.assertEqual(caught.exception.code, "approve_readback_missing")
            self.assertEqual(caught.exception.exit_code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(post.call_count, 1)
            verify.assert_called_once()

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

    def test_recovery_requires_bound_identity_without_posting_or_user_read(self):
        client = self.Client()
        binding = {"approval_actor": "alice", "approval_actor_id": ACTOR_ID, "approval_sha": HEAD}
        params = {"url": URL, "expected_sha": HEAD}
        with patch("t_gitlab.devplatform.read_devplatform", side_effect=client.snapshot), \
                patch("t_gitlab.devplatform.verify_corporate_approval", return_value=True) as verify:
            result, code = reconcile_approval(client, params=params, pre_write={}, op_id="op-1")
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION)
            self.assertEqual(result["error"]["code"], "approve_identity_unavailable")
            self.assertEqual(client.events, [])
            verify.assert_not_called()
            result, code = reconcile_approval(client, params=params, pre_write=binding, op_id="op-1")
            self.assertEqual(code, EXIT_OK)
            self.assertEqual(result["account_id"], ACTOR_ID)
        self.assertFalse(any(event[0] == "post" or event[-1] == "/user" for event in client.events))


if __name__ == "__main__":
    unittest.main()
