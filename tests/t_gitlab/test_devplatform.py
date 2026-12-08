import io
import json
from email.message import Message
from pathlib import Path
import subprocess
import sys
import unittest
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.devplatform import (NoRedirect, approval_url, parse_snapshot, read_approvals, read_devplatform)
from t_gitlab.models import TGitlabError

HEAD, OLD = "a" * 40, "b" * 40


def entry(name, sha=HEAD):
    return {"kind": "Approval", "attributes": {"sha": sha, "user": {"kind": "User", "attributes": {"preferredUsername": name}}}}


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

    def test_only_current_sha_and_deduplicate(self):
        self.assertEqual(parse_snapshot(snapshot(entry("old", OLD), entry("alice"), entry("alice"), entry("bob")), HEAD), ["alice", "bob"])
        self.assertEqual(parse_snapshot(snapshot(), HEAD), [])

    def test_wrong_head_and_malformed_are_not_empty_approvals(self):
        self.assert_code("devplatform_head_mismatch", lambda: parse_snapshot(snapshot(head=OLD), HEAD))
        for malformed in ({}, snapshot({}), snapshot(entry("")), snapshot(entry("alice", "invalid"))):
            self.assert_code("devplatform_contract", lambda: parse_snapshot(malformed, HEAD))

    def test_exact_url_and_unsupported_nested_project(self):
        self.assertTrue(approval_url("team%2Fapp", 12).endswith("/tenants/team/repositories/app/merge-requests/12"))
        for project in ("a%2Fb%2Fc", "a%2F..", "https%3A%2F%2Fother.invalid"):
            self.assert_code("devplatform_project_unsupported", lambda: approval_url(project, 12))
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://example.invalid"))

    def test_refresh_exactly_once_and_bearer_only_in_header(self):
        cli = Spirit()
        opener = Opener(http_error(401), Response(snapshot(entry("alice"))))
        result = read_devplatform(cli, "team%2Fapp", 12, HEAD, opener=opener)
        self.assertEqual(result["approved_by"], [{"user": {"username": "alice"}}])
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


if __name__ == "__main__":
    unittest.main()
