"""Offline corporate DevPlatform approval fixture helpers for standalone agent evals."""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

from .models import EXIT_BLOCKED, TGitlabError

EVAL_ACTOR_ID = "11111111-1111-4111-8111-111111111111"
EVAL_FOREIGN_URL = "https://gitlab.example.com/team/app/-/merge_requests/12"


class EvalApprovalDouble:
    """In-memory corporate DevPlatform approval state for EvalGitLabHarness."""

    def __init__(self) -> None:
        self.devplatform_user: dict[str, Any] = {
            "kind": "User",
            "self": f"https://devplatform.tcsbank.ru/api/v2/users/{EVAL_ACTOR_ID}",
            "attributes": {"id": EVAL_ACTOR_ID, "preferredUsername": "eval-agent"},
        }
        self.devplatform_approvals: list[dict[str, str]] = []
        self.devplatform_resolve_calls: list[tuple[str, str, int, str]] = []
        self.devplatform_post_calls: list[tuple[str, int, str, str]] = []
        self.devplatform_read_calls: list[str] = []
        self.native_approve_posts: list[str] = []

    def resolve_actor_id(
        self,
        client: Any,
        actor: str,
        project: str,
        iid: int,
        expected_sha: str,
    ) -> str:
        args = (actor, project, iid, expected_sha)
        self.devplatform_resolve_calls.append(args)
        if args != ("eval-agent", "team%2Fapp", 12, self.mr["sha"]):
            raise TGitlabError(
                "devplatform_actor_unresolved",
                "Eval actor is not active",
                exit_code=EXIT_BLOCKED,
            )
        attributes = self.devplatform_user.get("attributes") or {}
        self_ref = str(self.devplatform_user.get("self") or "").rstrip("/")
        uid = attributes.get("id") or self_ref.rsplit("/", 1)[-1]
        if uid != EVAL_ACTOR_ID:
            raise TGitlabError(
                "devplatform_actor_unresolved",
                "Eval actor UUID unavailable",
                exit_code=EXIT_BLOCKED,
            )
        return str(uid)

    def post_approval(
        self,
        client: Any,
        project: str,
        iid: int,
        expected_sha: str,
        actor_id: str,
    ) -> dict[str, Any]:
        self.devplatform_post_calls.append((project, iid, expected_sha, actor_id))
        if (
            (project, iid) != ("team%2Fapp", 12)
            or expected_sha != self.mr["sha"]
            or actor_id != EVAL_ACTOR_ID
        ):
            raise TGitlabError(
                "devplatform_eval_contract",
                "Invalid offline approval",
                exit_code=EXIT_BLOCKED,
            )
        approval = {
            "sha": expected_sha,
            "actor_id": actor_id,
            "username": self.user["username"],
        }
        if approval not in self.devplatform_approvals:
            self.devplatform_approvals.append(approval)
        self.approved_by = [{"user": self.user}]
        return {
            "status": 201,
            "http_status": 201,
            "request_id": "eval-approval",
            "sha": expected_sha,
            "actor_id": actor_id,
        }

    def read_devplatform(
        self,
        client: Any,
        project: str,
        iid: int,
        expected_sha: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.devplatform_read_calls.append(expected_sha)
        if (project, iid) != ("team%2Fapp", 12) or expected_sha != self.mr["sha"]:
            raise TGitlabError(
                "devplatform_eval_contract",
                "Invalid offline read",
                exit_code=EXIT_BLOCKED,
            )
        users = [
            {"user": {"id": approval["actor_id"], "username": approval["username"]}}
            for approval in self.devplatform_approvals
            if approval["sha"] == expected_sha
        ]
        return {
            "approved_by": users,
            "source": "devplatform",
            "sha": expected_sha,
            "request_id": "eval-read",
        }

    def native_approve_post(self, argv: list[str], path: str) -> subprocess.CompletedProcess:
        self.native_approve_posts.append(path)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="HTTP 404 Not Found")


@contextlib.contextmanager
def isolated_devplatform(harness: EvalApprovalDouble) -> Iterator[None]:
    """Patch DevPlatform integration points with offline doubles and block real openers."""
    from . import core_approval, devplatform

    names = "resolve_actor_id post_approval read_devplatform".split()
    patches = [
        mock.patch.object(module, name, getattr(harness, name), create=True)
        for module in (devplatform, core_approval)
        for name in names
    ]
    if hasattr(devplatform, "build_opener"):
        patches.append(
            mock.patch.object(
                devplatform,
                "build_opener",
                side_effect=AssertionError("offline eval DevPlatform connection"),
            )
        )
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield


def check_approval_eval(
    harness: Any,
    call: Callable[..., tuple[int, Any]],
    record: Callable[..., None],
    *,
    head_sha: str,
    new_sha: str,
) -> None:
    mr_url = harness.mr["web_url"]
    c_ap_bad, ap_bad = call(["approve", "--url", mr_url, "--expected-sha", new_sha])
    c_ap_ok, ap_ok = call(["approve", "--url", mr_url, "--expected-sha", head_sha])
    posts = harness.devplatform_post_calls
    pass_ok = (
        c_ap_bad == 1
        and ap_bad["error"]["details"]["observed_sha"] == head_sha
        and ap_bad["next_actions"][0]["kind"] == "diff"
        and c_ap_ok == 0
        and ap_ok["verified"]
        and ap_ok["account"] == "eval-agent"
        and posts == [("team%2Fapp", 12, head_sha, EVAL_ACTOR_ID)]
        and harness.devplatform_resolve_calls
        == [("eval-agent", "team%2Fapp", 12, head_sha)]
        and head_sha in harness.devplatform_read_calls
        and not harness.native_approve_posts
    )
    record(
        "approve_sha_pin_and_drift",
        pass_ok,
        expected_calls=2,
        error_recovery=True,
    )
    c_foreign, foreign = call(
        ["approve", "--url", EVAL_FOREIGN_URL, "--expected-sha", head_sha]
    )
    foreign_blocked = (
        c_foreign == EXIT_BLOCKED
        and foreign["error"]["code"] == "devplatform_host_unsupported"
        and len(posts) == 1
        and not harness.native_approve_posts
    )
    record(
        "approve_noncorporate_blocked",
        foreign_blocked,
        expected_calls=1,
        error_recovery=True,
    )
