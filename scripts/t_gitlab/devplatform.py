"""Read and submit corporate MR approvals through DevPlatform/Spirit only."""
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

from .models import EXIT_BLOCKED, EXIT_UNKNOWN_MUTATION, SHA_RE, TGitlabError

CORPORATE_HOST = "gitlab.tcsbank.ru"
ORIGIN = "https://devplatform.tcsbank.ru/api/v2"
USERS_ME_URL = f"{ORIGIN}/users/me"
MAX_BYTES = 8 * 1024 * 1024
HINT = "Restore Spirit authorization on Lenovo; retry the read, not the mutation."
WRITE_HINT = "Use `t-gitlab resume --op-id <op_id>` to verify whether the approval applied; never repeat it blindly."
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def corporate_approvals(host):
    return host.lower() in (CORPORATE_HOST, CORPORATE_HOST + ":443")


def error(code, message, *, exit_code=EXIT_BLOCKED, hint=HINT, **details):
    return TGitlabError(code, message, exit_code=exit_code, hint=hint, details=details)


def _uuid(value, *, code="devplatform_contract", message="Invalid DevPlatform user UUID"):
    if not isinstance(value, str) or not UUID_RE.fullmatch(value):
        raise error(code, message)
    return value.lower()


def approval_url(project, iid):
    segments = unquote(project).split("/")
    if len(segments) != 2 or any(not re.fullmatch(r"[A-Za-z0-9._-]+", s) or s in (".", "..") for s in segments):
        raise error("devplatform_project_unsupported", "DevPlatform requires a verified tenant/repository mapping")
    if type(iid) is not int or iid < 1:
        raise error("devplatform_invalid_iid", "Invalid MR IID")
    tenant, repo = (quote(s, safe="") for s in segments)
    return f"{ORIGIN}/tenants/{tenant}/repositories/{repo}/merge-requests/{iid}"


def _attributes(value, kind):
    if not isinstance(value, dict) or value.get("kind") != kind or not isinstance(value.get("attributes"), dict):
        raise error("devplatform_contract", f"Invalid {kind} resource")
    return value["attributes"]


def _user_identity(value, *, label="approval user"):
    attrs = _attributes(value, "User")
    name = attrs.get("preferredUsername")
    raw_id = attrs.get("id")
    if raw_id is None and isinstance(value, dict) and "id" in value:
        raw_id = value.get("id")
    if not isinstance(name, str) or not name.strip():
        raise error("devplatform_contract", f"Invalid {label} preferredUsername")
    if not isinstance(raw_id, str) or not UUID_RE.fullmatch(raw_id):
        raise error("devplatform_contract", f"Invalid {label} UUID")
    return {"id": raw_id.lower(), "username": name}


def _parse_snapshot_users(payload, expected_sha):
    """Validate the whole snapshot before returning current-HEAD user identities."""
    mr = _attributes(payload, "MergeRequest")
    head = mr.get("lastCommitSha")
    collection = mr.get("approvals")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head) or not isinstance(collection, dict) or collection.get("kind") != "Collection" or not isinstance(collection.get("contents"), list):
        raise error("devplatform_contract", "Invalid MR head or approvals collection")
    users = []
    seen = set()
    for entry in collection["contents"]:
        approval = _attributes(entry, "Approval")
        sha = approval.get("sha")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise error("devplatform_contract", "Invalid approval SHA")
        user = _user_identity(approval.get("user"))
        key = (user["id"], user["username"])
        if sha == head and key not in seen:
            seen.add(key)
            users.append(user)
    if head != expected_sha:
        raise error("devplatform_head_mismatch", "DevPlatform snapshot does not match expected HEAD", expected_sha=expected_sha, observed_sha=head)
    return users


def parse_snapshot(payload, expected_sha):
    """Return validated current-HEAD usernames (identities are used by read_devplatform)."""
    users = _parse_snapshot_users(payload, expected_sha)
    names = []
    for user in users:
        if user["username"] not in names:
            names.append(user["username"])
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


def _auth(client, action, deadline, clock):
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


def _get_json(client, url, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    opener = opener or build_opener(NoRedirect())
    deadline = clock() + 45
    token = _auth(client, "print-token", deadline, clock)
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
                return payload, response.headers.get("X-Request-ID")
        except HTTPError as exc:
            status, headers = exc.code, exc.headers
            exc.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            pass
        if status == 401 and not refreshed:
            refreshed = True
            _auth(client, "refresh-token", deadline, clock)
            token = _auth(client, "print-token", deadline, clock)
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


def read_devplatform(client, project, iid, expected_sha, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha):
        raise error("devplatform_head_missing", "A full expected MR HEAD is required")
    url = approval_url(project, iid)
    payload, request_id = _get_json(client, url, opener=opener, clock=clock, sleep=sleep)
    users = _parse_snapshot_users(payload, expected_sha)
    return {"approved_by": [{"user": user} for user in users],
            "source": "devplatform", "sha": expected_sha, "request_id": request_id}


def read_approvals(client, host, project, iid, expected_sha):
    if corporate_approvals(host):
        return read_devplatform(client, project, iid, expected_sha)
    return client.get(host, f"/projects/{project}/merge_requests/{iid}/approvals")


def resolve_actor_id(client, actor, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    """Resolve the active Spirit/DevPlatform account and confirm it matches actor."""
    if not isinstance(actor, str) or not actor.strip():
        raise error("approve_identity_unavailable", "Active actor username is unavailable")
    payload, _ = _get_json(client, USERS_ME_URL, opener=opener, clock=clock, sleep=sleep)
    attrs = _attributes(payload, "User")
    name = attrs.get("preferredUsername")
    raw_id = attrs.get("id")
    if raw_id is None and isinstance(payload, dict) and "id" in payload:
        raw_id = payload.get("id")
    if not isinstance(name, str) or name != actor.strip():
        raise error("approve_identity_unavailable", "Active DevPlatform account does not match the GitLab actor")
    return _uuid(raw_id)


def post_approval(client, project, iid, expected_sha, actor_id, *, opener=None, clock=time.monotonic):
    """POST one DevPlatform Approval; uncertain transport outcomes are never retried."""
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha):
        raise error("devplatform_head_missing", "A full expected MR HEAD is required")
    actor_id = _uuid(actor_id, code="approve_identity_unavailable", message="A confirmed DevPlatform actor UUID is required")
    url = approval_url(project, iid) + "/approvals"
    payload = {"kind": "Approval", "attributes": {
        "sha": expected_sha,
        "user": {"kind": "Reference", "resourceKind": "User", "identifier": {"name": "id", "value": actor_id}},
    }}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    opener = opener or build_opener(NoRedirect())
    deadline = clock() + 45
    token = _auth(client, "print-token", deadline, clock)
    refreshed = False
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise error("devplatform_timeout", "DevPlatform approval request deadline exceeded", hint=WRITE_HINT)
        request = Request(url, data=data, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json",
        }, method="POST")
        status = None
        headers = None
        try:
            with opener.open(request, timeout=min(15, remaining)) as response:
                status, headers = response.status, response.headers
                if status == 201:
                    return {"created": True, "http_status": status, "request_id": headers.get("X-Request-ID")}
                raise error("devplatform_mutation_unknown", "DevPlatform returned an unexpected approval status",
                            exit_code=EXIT_UNKNOWN_MUTATION, hint=WRITE_HINT, http_status=status)
        except HTTPError as exc:
            status, headers = exc.code, exc.headers
            exc.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            raise error("devplatform_mutation_unknown", "DevPlatform approval request outcome is uncertain",
                        exit_code=EXIT_UNKNOWN_MUTATION, hint=WRITE_HINT) from None
        if status == 401 and not refreshed:
            refreshed = True
            _auth(client, "refresh-token", deadline, clock)
            token = _auth(client, "print-token", deadline, clock)
            continue
        if status == 401:
            raise error("devplatform_auth", "DevPlatform denied the approval", http_status=401)
        if status == 403:
            raise error("devplatform_forbidden", "DevPlatform denied the approval", http_status=403)
        if status == 429 or status == 409 or (status is not None and (300 <= status < 400 or status >= 500)):
            raise error("devplatform_mutation_unknown", "DevPlatform approval outcome is uncertain",
                        exit_code=EXIT_UNKNOWN_MUTATION, hint=WRITE_HINT, http_status=status)
        raise error("devplatform_http", "DevPlatform rejected the approval", http_status=status)


def original_approval_actor(pre_write, expected_sha):
    """Recover the username bound before the approval POST, never the active user."""
    actor = pre_write.get("approval_actor") if isinstance(pre_write, dict) else None
    if (not isinstance(actor, str) or not actor.strip()
            or not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha)
            or pre_write.get("approval_sha") != expected_sha):
        raise error("approve_identity_unavailable", "Original approval username or SHA is unavailable")
    return actor


def original_approval_identity(pre_write, expected_sha):
    """Recover both username and DevPlatform UUID bound before the approval POST."""
    actor = original_approval_actor(pre_write, expected_sha)
    raw_id = pre_write.get("approval_actor_id") if isinstance(pre_write, dict) else None
    if not isinstance(raw_id, str) or not UUID_RE.fullmatch(raw_id):
        raise error("approve_identity_unavailable", "Original DevPlatform approval actor UUID is unavailable")
    return actor, raw_id.lower()


def verify_corporate_approval(client, host, project, iid, expected_sha, actor, actor_id=None):
    """Confirm the exact original username and UUID on a pinned DevPlatform and GitLab HEAD."""
    if not corporate_approvals(host) or not isinstance(actor, str) or not actor.strip():
        raise error("approve_identity_unavailable", "Original approval username or host is unavailable")
    wanted_id = _uuid(actor_id, code="approve_identity_unavailable", message="Original DevPlatform approval actor UUID is unavailable") if actor_id is not None else None
    approvals = read_devplatform(client, project, iid, expected_sha)
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    observed = str(after.get("sha") or "").lower() if isinstance(after, dict) else ""
    if observed != expected_sha:
        raise error("devplatform_head_mismatch", "GitLab HEAD changed or is unavailable after approval readback",
                    expected_sha=expected_sha, observed_sha=observed or None)
    return any(
        entry["user"]["username"] == actor and (wanted_id is None or entry["user"]["id"] == wanted_id)
        for entry in approvals["approved_by"]
    )
