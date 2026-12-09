"""Read corporate MR approvals from DevPlatform, never from GitLab notes/rules."""
from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import EXIT_BLOCKED, SHA_RE, TGitlabError

CORPORATE_HOST = "gitlab.tcsbank.ru"
ORIGIN = "https://devplatform.tcsbank.ru/api/v2"
MAX_BYTES = 8 * 1024 * 1024
HINT = "Restore Spirit authorization on Lenovo; retry the read, not the mutation."


def corporate_approvals(host):
    return host.lower() in (CORPORATE_HOST, CORPORATE_HOST + ":443")


def error(code, message, **details):
    return TGitlabError(code, message, exit_code=EXIT_BLOCKED, hint=HINT, details=details)


def approval_url(project, iid):
    segments = unquote(project).split("/")
    if len(segments) != 2 or any(not re.fullmatch(r"[A-Za-z0-9._-]+", s) or s in (".", "..") for s in segments):
        raise error("devplatform_project_unsupported", "DevPlatform requires a verified tenant/repository mapping")
    if type(iid) is not int or iid < 1:
        raise error("devplatform_invalid_iid", "Invalid MR IID")
    tenant, repo = (quote(s, safe="") for s in segments)
    return f"{ORIGIN}/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}"


def parse_snapshot(payload, expected_sha):
    """Validate the whole snapshot before returning current-HEAD usernames."""
    def attributes(value, kind):
        if not isinstance(value, dict) or value.get("kind") != kind or not isinstance(value.get("attributes"), dict):
            raise error("devplatform_contract", f"Invalid {kind} resource")
        return value["attributes"]

    mr = attributes(payload, "MergeRequest")
    head = mr.get("lastCommitSha")
    collection = mr.get("approvals")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head) or not isinstance(collection, dict) or collection.get("kind") != "Collection" or not isinstance(collection.get("contents"), list):
        raise error("devplatform_contract", "Invalid MR head or approvals collection")
    names = []
    for entry in collection["contents"]:
        approval = attributes(entry, "Approval")
        sha = approval.get("sha")
        name = attributes(approval.get("user"), "User").get("preferredUsername")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha) or not isinstance(name, str) or not name.strip():
            raise error("devplatform_contract", "Invalid approval SHA or username")
        if sha == head and name not in names:
            names.append(name)
    if head != expected_sha:
        raise error("devplatform_head_mismatch", "DevPlatform snapshot does not match expected HEAD", expected_sha=expected_sha, observed_sha=head)
    return names


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def retry_delay(headers, attempt):
    value = headers.get("Retry-After") if headers else None
    if value:
        try:
            return max(0, int(value))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return 0.5 * (2 ** attempt) + random.uniform(0, 0.25)


def read_devplatform(client, project, iid, expected_sha, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha):
        raise error("devplatform_head_missing", "A full expected MR HEAD is required")
    url = approval_url(project, iid)
    opener = opener or build_opener(NoRedirect())
    deadline = clock() + 45

    def auth(action):
        remaining = deadline - clock()
        if remaining <= 0:
            raise error("devplatform_timeout", "DevPlatform read deadline exceeded")
        try:
            proc = client._run_subprocess(["dp", "auth", action], timeout=min(15, remaining))
        except (TGitlabError, OSError):
            raise error("devplatform_auth", "Spirit authorization command failed") from None
        if proc.returncode != 0:
            raise error("devplatform_auth", "Spirit authorization command failed")
        if action == "print-token":
            token = (proc.stdout or "").strip()
            if not token or len(token) > 65536 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
                raise error("devplatform_auth", "Spirit returned no valid access token")
            return token
        return None

    token = auth("print-token")
    refreshed = False
    retries = 0
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise error("devplatform_timeout", "DevPlatform read deadline exceeded")
        request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"}, method="GET")
        status = None
        headers = None
        try:
            with opener.open(request, timeout=min(15, remaining)) as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    raise error("devplatform_contract", "Unexpected DevPlatform response status or content type")
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise error("devplatform_contract", "DevPlatform response exceeded size limit")
                try:
                    payload = json.loads(raw)
                except (ValueError, UnicodeError):
                    raise error("devplatform_contract", "Invalid DevPlatform JSON") from None
                if clock() >= deadline:
                    raise error("devplatform_timeout", "DevPlatform read deadline exceeded")
                names = parse_snapshot(payload, expected_sha)
                return {"approved_by": [{"user": {"username": name}} for name in names],
                        "source": "devplatform", "sha": expected_sha,
                        "request_id": response.headers.get("X-Request-ID")}
        except HTTPError as exc:
            status, headers = exc.code, exc.headers
            exc.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            pass
        if status == 401 and not refreshed:
            refreshed = True
            auth("refresh-token")
            token = auth("print-token")
            continue
        if status in (401, 403):
            raise error("devplatform_auth" if status == 401 else "devplatform_forbidden", "DevPlatform denied the read", http_status=status)
        if status is not None and status not in (429, 502, 503, 504):
            raise error("devplatform_http", "DevPlatform rejected the read", http_status=status)
        delay = retry_delay(headers, retries)
        if retries >= 2 or delay >= deadline - clock():
            raise error("devplatform_unavailable", "DevPlatform read could not complete", http_status=status)
        retries += 1
        sleep(delay)


def read_approvals(client, host, project, iid, expected_sha):
    if corporate_approvals(host):
        return read_devplatform(client, project, iid, expected_sha)
    return client.get(host, f"/projects/{project}/merge_requests/{iid}/approvals")


def original_approval_actor(pre_write, expected_sha):
    """Recover the username bound before the approval POST, never the active user."""
    actor = pre_write.get("approval_actor") if isinstance(pre_write, dict) else None
    if (not isinstance(actor, str) or not actor.strip()
            or not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha)
            or pre_write.get("approval_sha") != expected_sha):
        raise error("approve_identity_unavailable", "Original approval username or SHA is unavailable")
    return actor


def verify_corporate_approval(client, host, project, iid, expected_sha, actor):
    """Confirm the exact original actor on a pinned DevPlatform and GitLab HEAD."""
    if not corporate_approvals(host) or not isinstance(actor, str) or not actor.strip():
        raise error("approve_identity_unavailable", "Original approval username or host is unavailable")
    approvals = read_devplatform(client, project, iid, expected_sha)
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    observed = str(after.get("sha") or "").lower() if isinstance(after, dict) else ""
    if observed != expected_sha:
        raise error("devplatform_head_mismatch", "GitLab HEAD changed or is unavailable after approval readback",
                    expected_sha=expected_sha, observed_sha=observed or None)
    return any(entry["user"]["username"] == actor for entry in approvals["approved_by"])
