import io
import json
from email.message import Message
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.devplatform import (
    NoRedirect,
    approval_url,
    original_approval_actor,
    original_approval_identity,
    parse_snapshot,
    read_approvals,
    read_devplatform,
    require_corporate_host,
    verify_corporate_approval,
)
from t_gitlab.models import TGitlabError

HEAD, OLD = "a" * 40, "b" * 40
ALICE_ID = "11111111-1111-4111-8111-111111111111"
BOB_ID = "22222222-2222-4222-8222-222222222222"


def entry(name, user_id, sha=HEAD):
    return {
        "kind": "Approval",
        "attributes": {
            "sha": sha,
            "user": {
                "kind": "User",
                "attributes": {"preferredUsername": name, "id": user_id},
            },
        },
    }


def snapshot(*entries, head=HEAD):
    return {"kind": "MergeRequest", "attributes": {"lastCommitSha": head, "approvals": {"kind": "Collection", "contents": list(entries)}}}


class Spirit:
    def __init__(self):
        self.calls = []

    def _run_subprocess(self, argv, **kwargs):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="synthetic-token-" + str(len(self.calls)), stderr="")

    def get(self, *args):
        raise AssertionError("must not read GitLab REST approvals")


class Response(io.BytesIO):
    status = 200

    def __init__(self, value, content_type="application/json"):
        super().__init__(json.dumps(value).encode())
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


class DevPlatformTests(unittest.TestCase):
    def assert_code(self, code, fn):
        with self.assertRaises(TGitlabError) as caught:
            fn()
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn("synthetic-token", str(caught.exception))

    def read(self, payload, expected=HEAD):
        return read_devplatform(Spirit(), "team%2Fapp", 12, expected,
                                opener=Opener(Response(payload)), sleep=lambda _: None)

    def test_only_current_sha_and_deduplicate(self):
        self.assertEqual(parse_snapshot(snapshot(entry("old", ALICE_ID, OLD), entry("alice", ALICE_ID),
                                                 entry("alice", ALICE_ID), entry("bob", BOB_ID)), HEAD),
                         ["alice", "bob"])
        self.assertEqual(parse_snapshot(snapshot(), HEAD), [])
        self.assertEqual(
            self.read(snapshot(entry("alice", ALICE_ID), entry("alice", ALICE_ID), entry("bob", BOB_ID)))["approved_by"],
            [{"user": {"id": ALICE_ID, "username": "alice"}},
             {"user": {"id": BOB_ID, "username": "bob"}}],
        )
        self.assertEqual(self.read(snapshot())["approved_by"], [])
        for bad_id in ("", "not-a-uuid"):
            self.assertEqual(self.read(snapshot(entry("alice", bad_id)))["approved_by"],
                             [{"user": {"username": "alice"}}])

    def test_uuid_from_user_self_or_attributes_id_and_conflict_omits_id(self):
        node = {
            "kind": "User",
            "attributes": {"preferredUsername": "alice"},
            "self": f"https://devplatform.tcsbank.ru/api/v2/users/{ALICE_ID.upper()}",
        }
        approval = {"kind": "Approval", "attributes": {"sha": HEAD, "user": node}}
        self.assertEqual(self.read(snapshot(approval))["approved_by"],
                         [{"user": {"id": ALICE_ID, "username": "alice"}}])
        conflicting = {
            "kind": "User",
            "attributes": {"preferredUsername": "alice", "id": BOB_ID},
            "self": f"https://devplatform.tcsbank.ru/api/v2/users/{ALICE_ID}",
        }
        approval_conflict = {"kind": "Approval", "attributes": {"sha": HEAD, "user": conflicting}}
        self.assertEqual(self.read(snapshot(approval_conflict))["approved_by"],
                         [{"user": {"username": "alice"}}])

    def test_wrong_head_and_malformed_are_not_empty_approvals(self):
        self.assert_code("devplatform_head_mismatch", lambda: self.read(snapshot(head=OLD)))
        malformed = (
            {},
            snapshot({}),
            snapshot(entry("", ALICE_ID)),
            snapshot(entry("alice", ALICE_ID, "invalid")),
        )
        for payload in malformed:
            self.assert_code("devplatform_contract", lambda payload=payload: self.read(payload))

    def test_corporate_host_required_for_approval_operations(self):
        for host in ("gitlab.tcsbank.ru", "GitLab.TCSBank.ru:443"):
            require_corporate_host(host)
        for host in ("gitlab.example", "gitlab.tcsbank.ru:8443", "GitLab.TCSBank.ru.evil.example"):
            self.assert_code("devplatform_host_unsupported", lambda h=host: require_corporate_host(h))

    def test_exact_url_and_unsupported_nested_project(self):
        self.assertTrue(approval_url("team%2Fapp", 12).endswith("/tenants/team/repositories/app/merge-requests/12"))
        for project in ("a%2Fb%2Fc", "a%2F..", "https%3A%2F%2Fother.invalid"):
            self.assert_code("devplatform_project_unsupported", lambda: approval_url(project, 12))
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://example.invalid"))

    def test_refresh_exactly_once_and_bearer_only_in_header(self):
        cli = Spirit()
        opener = Opener(http_error(401), Response(snapshot(entry("alice", ALICE_ID))))
        result = read_devplatform(cli, "team%2Fapp", 12, HEAD, opener=opener)
        self.assertEqual(result["approved_by"], [{"user": {"id": ALICE_ID, "username": "alice"}}])
        self.assertEqual(result["request_id"], "fixture-id")
        self.assertEqual([x[-1] for x in cli.calls], ["print-token", "refresh-token", "print-token"])
        self.assertEqual([r.get_header("Authorization") for r in opener.requests], ["Bearer synthetic-token-1", "Bearer synthetic-token-3"])
        self.assertTrue(all("synthetic-token" not in r.full_url for r in opener.requests))

    def test_second_401_and_403_are_terminal(self):
        for statuses, commands, code in [([401, 401], 3, "devplatform_auth"), ([403], 1, "devplatform_forbidden"), ([302], 1, "devplatform_http")]:
            cli = Spirit()
            opener = Opener(*(http_error(status) for status in statuses))
            self.assert_code(code, lambda: read_devplatform(cli, "team%2Fapp", 12, HEAD, opener=opener))
            self.assertEqual(len(cli.calls), commands)
            self.assertEqual(len(opener.requests), len(statuses))

    def test_transient_retry_bounded_and_retry_after(self):
        delays = []
        opener = Opener(http_error(429, 2), http_error(503, 1), Response(snapshot()))
        self.assertEqual(read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=opener, sleep=delays.append)["approved_by"], [])
        self.assertEqual(delays, [2, 1])
        opener = Opener(http_error(503, 0), http_error(503, 0), http_error(503, 0))
        self.assert_code("devplatform_unavailable", lambda: read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=opener, sleep=lambda _: None))
        self.assertEqual(len(opener.requests), 3)

    def test_invalid_token_and_html_do_not_leak_or_retry(self):
        cli = Spirit()
        cli._run_subprocess = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="synthetic-token-1\nwarning", stderr="")
        self.assert_code("devplatform_auth", lambda: read_devplatform(cli, "team%2Fapp", 12, HEAD, opener=Opener()))
        self.assert_code("devplatform_contract", lambda: read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=Opener(Response(snapshot(), "text/html"))))

    def test_corporate_dispatch_never_falls_back_to_rest(self):
        cli = Spirit()
        self.assert_code("devplatform_project_unsupported", lambda: read_approvals(cli, "gitlab.tcsbank.ru", "nested%2Fteam%2Fapp", 12, HEAD))
        cli.get = lambda host, path: (host, path)
        self.assertEqual(read_approvals(cli, "gitlab.example", "team%2Fapp", 12, HEAD), ("gitlab.example", "/projects/team%2Fapp/merge_requests/12/approvals"))

    def test_recovery_requires_original_actor_and_sha(self):
        self.assertEqual(original_approval_actor({"approval_actor": "alice", "approval_sha": HEAD}, HEAD), "alice")
        self.assertEqual(
            original_approval_identity(
                {"approval_actor": "alice", "approval_actor_id": ALICE_ID.upper(), "approval_sha": HEAD},
                HEAD,
            ),
            ("alice", ALICE_ID),
        )
        for record in ({}, {"approval_actor": "alice", "approval_sha": OLD}, {"approval_actor": "", "approval_sha": HEAD}, None):
            self.assert_code("approve_identity_unavailable", lambda: original_approval_actor(record, HEAD))
        for record in (
            {"approval_actor": "alice", "approval_sha": HEAD},
            {"approval_actor": "alice", "approval_actor_id": "", "approval_sha": HEAD},
            {"approval_actor": "alice", "approval_actor_id": "not-a-uuid", "approval_sha": HEAD},
        ):
            self.assert_code(
                "approve_identity_unavailable",
                lambda record=record: original_approval_identity(record, HEAD),
            )

    def test_current_approval_uuid_must_come_from_same_approval(self):
        missing = {"kind": "Approval", "attributes": {"sha": HEAD, "user": {"kind": "User", "attributes": {"preferredUsername": "alice"}}}}
        payload = snapshot(entry("alice", ALICE_ID, OLD), missing)
        read = read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=Opener(Response(payload)), sleep=lambda _: None)
        self.assertEqual(read["approved_by"], [{"user": {"username": "alice"}}])

        cli = Spirit()
        cli.get = lambda host, path: {"sha": HEAD}
        with patch("t_gitlab.devplatform.build_opener", side_effect=lambda *_: Opener(Response(payload))):
            self.assertFalse(verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice", ALICE_ID))

        positive = snapshot(entry("alice", BOB_ID, OLD), entry("alice", ALICE_ID))
        read = read_devplatform(Spirit(), "team%2Fapp", 12, HEAD, opener=Opener(Response(positive)), sleep=lambda _: None)
        self.assertEqual(read["approved_by"], [{"user": {"id": ALICE_ID, "username": "alice"}}])
        with patch("t_gitlab.devplatform.build_opener", side_effect=lambda *_: Opener(Response(positive))):
            self.assertTrue(verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice", ALICE_ID))

    def test_readback_uses_bound_actor_and_rechecks_gitlab_head(self):
        cli = Spirit()
        reads = []
        def get(host, path):
            reads.append((host, path))
            return {"sha": HEAD}
        cli.get = get
        approvals = {"approved_by": [{"user": {"id": ALICE_ID, "username": "alice"}}]}
        with patch("t_gitlab.devplatform.read_devplatform", return_value=approvals):
            self.assertTrue(verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice", ALICE_ID))
            self.assertFalse(verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "bob", ALICE_ID))
            self.assertFalse(verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice", BOB_ID))
            self.assertEqual(reads, [("gitlab.tcsbank.ru", "/projects/team%2Fapp/merge_requests/12")] * 3)
            for head in (OLD, None):
                cli.get = lambda *_: {"sha": head}
                self.assert_code("devplatform_head_mismatch", lambda: verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice", ALICE_ID))
        self.assert_code("approve_identity_unavailable", lambda: verify_corporate_approval(cli, "gitlab.tcsbank.ru", "team%2Fapp", 12, HEAD, "alice"))
        self.assert_code("devplatform_host_unsupported", lambda: verify_corporate_approval(cli, "gitlab.example", "team%2Fapp", 12, HEAD, "alice", ALICE_ID))

    def test_read_devplatform_extracts_merge_flags_with_unconditional_merge(self):
        payload = snapshot()
        payload["attributes"].update({
            "spiritCanBeMerged": True,
            "canBeMerged": True,
            "policyOverrides": {
                "kind": "Collection",
                "contents": [{"kind": "PolicyOverride", "attributes": {"type": "UnconditionalMerge"}}],
            },
        })
        read = self.read(payload)
        self.assertIs(read["spirit_can_be_merged"], True)
        self.assertIs(read["can_be_merged"], True)
        self.assertIs(read["unconditional_merge"], True)

    def test_read_devplatform_extracts_merge_flags_without_unconditional_merge(self):
        payload = snapshot()
        payload["attributes"].update({
            "spiritCanBeMerged": False,
            "canBeMerged": False,
            "policyOverrides": {"kind": "Collection", "contents": []},
        })
        read = self.read(payload)
        self.assertIs(read["spirit_can_be_merged"], False)
        self.assertIs(read["can_be_merged"], False)
        self.assertIs(read["unconditional_merge"], False)


if __name__ == "__main__":
    unittest.main()
