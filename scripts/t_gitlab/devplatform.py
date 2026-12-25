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
from urllib.parse import quote, unquote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import EXIT_BLOCKED, EXIT_UNKNOWN_MUTATION, SHA_RE, TGitlabError

CORPORATE_HOST = "gitlab.tcsbank.ru"
ORIGIN = "https://devplatform.tcsbank.ru/api/v2"
MAX_BYTES = 8 * 1024 * 1024
HINT = "Restore Spirit authorization on Lenovo; retry the read, not the mutation."
WRITE_HINT = "Use `t-gitlab resume --op-id <op_id>` to verify whether the approval applied; never repeat it blindly."
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _record_timing(action_type, resource_key, started, outcome, stage="external_request"):
    try:
        from operation_timings import record_event
    except Exception:
        try:
            from ..operation_timings import record_event
        except Exception:
            return
    try:
        record_event(
            action_type=action_type,
            stage=stage,
            tool="t-gitlab",
            host="lenovo",
            started_at=time.time() - (time.monotonic() - started),
            duration_ms=(time.monotonic() - started) * 1000,
            outcome=outcome,
            resource_key=resource_key or "devplatform",
        )
    except Exception:
        pass


def corporate_approvals(host):
    return host.lower() in (CORPORATE_HOST, CORPORATE_HOST + ":443")


def require_corporate_host(host):
    if not corporate_approvals(host):
        raise error("devplatform_host_unsupported", "Approval operations require the corporate DevPlatform mapping")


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


def _pinned_mr(payload, expected_sha):
    mr = _attributes(payload, "MergeRequest")
    head = mr.get("lastCommitSha")
    if not isinstance(head, str) or not SHA_RE.fullmatch(head):
        raise error("devplatform_contract", "Invalid DevPlatform MR head")
    if head != expected_sha:
        raise error("devplatform_head_mismatch", "DevPlatform snapshot does not match expected HEAD",
                    expected_sha=expected_sha, observed_sha=head)
    return mr


def _iter_user_nodes(value):
    if isinstance(value, dict):
        if value.get("kind") == "User" and isinstance(value.get("attributes"), dict):
            yield value
        for child in value.values():
            yield from _iter_user_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_user_nodes(child)


def _uuid_token(raw):
    if not isinstance(raw, str) or not raw.strip():
        raise error("devplatform_contract", "Invalid DevPlatform user UUID")
    text = raw.strip()
    if UUID_RE.fullmatch(text):
        return text.lower()
    path = urlparse(text).path.rstrip("/")
    token = unquote(path.rsplit("/", 1)[-1]) if path else ""
    if not UUID_RE.fullmatch(token):
        raise error("devplatform_contract", "Invalid DevPlatform user UUID from self link or id")
    return token.lower()


def _user_node_uuid(user):
    attrs = user["attributes"]
    tokens = []
    if user.get("self") is not None:
        tokens.append(_uuid_token(user["self"]))
    if attrs.get("id") is not None:
        tokens.append(_uuid_token(attrs["id"]))
    if not tokens:
        return None
    unique = set(tokens)
    if len(unique) != 1:
        raise error("devplatform_contract", "Conflicting DevPlatform user UUIDs")
    return unique.pop()


def _extract_actor_uuid(payload, actor):
    matched = 0
    matches = []
    for node in _iter_user_nodes(payload):
        if node["attributes"].get("preferredUsername") == actor:
            matched += 1
            uid = _user_node_uuid(node)
            if uid is not None:
                matches.append(uid)
    if not matched:
        raise error("approve_identity_unavailable", "Actor is not present in the pinned DevPlatform MR")
    if not matches:
        raise error("devplatform_contract", "DevPlatform user UUID is missing")
    unique = set(matches)
    if len(unique) != 1:
        raise error("devplatform_contract", "Conflicting DevPlatform UUIDs for actor")
    return unique.pop()


def _approval_users(payload, expected_sha):
    mr = _pinned_mr(payload, expected_sha)
    collection = mr.get("approvals")
    if not isinstance(collection, dict) or collection.get("kind") != "Collection" or not isinstance(collection.get("contents"), list):
        raise error("devplatform_contract", "Invalid approvals collection")
    head = mr["lastCommitSha"]
    users = []
    for entry in collection["contents"]:
        approval = _attributes(entry, "Approval")
        sha = approval.get("sha")
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise error("devplatform_contract", "Invalid approval SHA")
        user = approval.get("user")
        attrs = _attributes(user, "User")
        name = attrs.get("preferredUsername")
        if not isinstance(name, str) or not name.strip():
            raise error("devplatform_contract", "Invalid approval user preferredUsername")
        if sha == head:
            users.append((name, user))
    return users


def parse_snapshot(payload, expected_sha):
    """Return validated current-HEAD usernames without requiring unrelated UUIDs."""
    names = []
    for name, _ in _approval_users(payload, expected_sha):
        if name not in names:
            names.append(name)
    return names


def parse_merge_flags(payload, expected_sha):
    """Extract DevPlatform mergeability and policy-override flags for expected_sha."""
    mr = payload["attributes"]
    spirit = mr.get("spiritCanBeMerged")
    can_merge = mr.get("canBeMerged")
    overrides = mr.get("policyOverrides")
    unconditional = False
    if isinstance(overrides, dict) and overrides.get("kind") == "Collection":
        contents = overrides.get("contents")
        if isinstance(contents, list):
            for entry in contents:
                if not isinstance(entry, dict) or entry.get("kind") != "PolicyOverride":
                    continue
                attrs = entry.get("attributes")
                if not isinstance(attrs, dict) or attrs.get("type") != "UnconditionalMerge":
                    continue
                commit_sha = attrs.get("commitSha")
                if commit_sha is None or commit_sha == expected_sha:
                    unconditional = True
                    break
    return {
        "spirit_can_be_merged": spirit if type(spirit) is bool else None,
        "can_be_merged": can_merge if type(can_merge) is bool else None,
        "unconditional_merge": unconditional,
    }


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
    started = time.monotonic()
    try:
        proc = client._run_subprocess(["dp", "auth", action], timeout=min(15, remaining))
    except (TGitlabError, OSError):
        _record_timing(f"t-gitlab:dp-auth:{action}", action, started, "error", stage="auth")
        raise error("devplatform_auth", "Spirit authorization command failed") from None
    _record_timing(f"t-gitlab:dp-auth:{action}", action, started,
                   "ok" if proc.returncode == 0 else "error", stage="auth")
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
        attempt_started = time.monotonic()
        attempt_outcome = "ok"
        try:
            with opener.open(request, timeout=min(15, remaining)) as response:
                if response.status != 200 or response.headers.get_content_type() != "application/json":
                    attempt_outcome = "contract_error"
                    raise error("devplatform_contract", "Unexpected DevPlatform response status or content type")
                raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    attempt_outcome = "contract_error"
                    raise error("devplatform_contract", "DevPlatform response exceeded size limit")
                try:
                    payload = json.loads(raw)
                except (ValueError, UnicodeError):
                    attempt_outcome = "contract_error"
                    raise error("devplatform_contract", "Invalid DevPlatform JSON") from None
                if clock() >= deadline:
                    attempt_outcome = "timeout"
                    raise error("devplatform_timeout", "DevPlatform read deadline exceeded")
                return payload, response.headers.get("X-Request-ID")
        except HTTPError as exc:
            status, headers = exc.code, exc.headers
            attempt_outcome = f"http_{exc.code}"
            exc.close()
        except (URLError, TimeoutError, OSError, HTTPException):
            attempt_outcome = "error"
        finally:
            _record_timing("t-gitlab:devplatform:http:GET",
                           urlparse(url).path, attempt_started, attempt_outcome)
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
        retry_started = time.monotonic()
        sleep(delay)
        _record_timing("t-gitlab:devplatform:retry-after",
                       urlparse(url).path, retry_started, "ok", stage="retry")


def read_devplatform(client, project, iid, expected_sha, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha):
        raise error("devplatform_head_missing", "A full expected MR HEAD is required")
    payload, request_id = _get_json(client, approval_url(project, iid), opener=opener, clock=clock, sleep=sleep)
    users = _approval_users(payload, expected_sha)
    flags = parse_merge_flags(payload, expected_sha)
    names = []
    ids = {}
    for name, node in users:
        if name not in ids:
            names.append(name)
            ids[name] = set()
        try:
            uid = _user_node_uuid(node)
        except TGitlabError:
            uid = None
        if uid is not None:
            ids[name].add(uid)
    approved_by = []
    for name in names:
        user = {"username": name}
        if len(ids[name]) == 1:
            user["id"] = next(iter(ids[name]))
        approved_by.append({"user": user})
    return {"approved_by": approved_by, "source": "devplatform", "sha": expected_sha, "request_id": request_id, **flags}


def read_approvals(client, host, project, iid, expected_sha):
    if corporate_approvals(host):
        return read_devplatform(client, project, iid, expected_sha)
    return client.get(host, f"/projects/{project}/merge_requests/{iid}/approvals")


def resolve_actor_id(client, actor, project, iid, expected_sha, *, opener=None, clock=time.monotonic, sleep=time.sleep):
    """Resolve the actor UUID from the pinned current DevPlatform MR only."""
    if not isinstance(actor, str) or not actor.strip():
        raise error("approve_identity_unavailable", "Active actor username is unavailable")
    if not isinstance(expected_sha, str) or not SHA_RE.fullmatch(expected_sha):
        raise error("devplatform_head_missing", "A full expected MR HEAD is required")
    url = approval_url(project, iid)
    payload, _ = _get_json(client, url, opener=opener, clock=clock, sleep=sleep)
    _pinned_mr(payload, expected_sha)
    return _extract_actor_uuid(payload, actor.strip())


def post_approval(client, project, iid, expected_sha, actor_id, *, opener=None, clock=time.monotonic):
    """POST one DevPlatform Approval; no failure or auth refresh retries the POST."""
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
    remaining = deadline - clock()
    if remaining <= 0:
        raise error("devplatform_timeout", "DevPlatform approval request deadline exceeded", hint=WRITE_HINT)
    request = Request(url, data=data, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json",
    }, method="POST")
    status = None
    headers = None
    post_started = time.monotonic()
    post_outcome = "ok"
    try:
        with opener.open(request, timeout=min(15, remaining)) as response:
            status, headers = response.status, response.headers
            if status == 201:
                return {"created": True, "http_status": status, "request_id": headers.get("X-Request-ID")}
            post_outcome = f"http_{status}"
            raise error("devplatform_mutation_unknown", "DevPlatform returned an unexpected approval status",
                        exit_code=EXIT_UNKNOWN_MUTATION, hint=WRITE_HINT, http_status=status)
    except HTTPError as exc:
        status, headers = exc.code, exc.headers
        post_outcome = f"http_{exc.code}"
        exc.close()
    except (URLError, TimeoutError, OSError, HTTPException):
        post_outcome = "error"
        raise error("devplatform_mutation_unknown", "DevPlatform approval request outcome is uncertain",
                    exit_code=EXIT_UNKNOWN_MUTATION, hint=WRITE_HINT) from None
    finally:
        _record_timing("t-gitlab:devplatform:http:POST",
                       urlparse(url).path, post_started, post_outcome)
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


def verify_corporate_approval(client, host, project, iid, expected_sha, actor, actor_id=None, *, output=None):
    """Confirm the exact bound username and UUID on a pinned DevPlatform and GitLab HEAD."""
    require_corporate_host(host)
    if not isinstance(actor, str) or not actor.strip():
        raise error("approve_identity_unavailable", "Original approval username is unavailable")
    wanted_id = _uuid(actor_id, code="approve_identity_unavailable",
                      message="Original DevPlatform approval actor UUID is unavailable")
    approvals = read_devplatform(client, project, iid, expected_sha)
    after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    observed = str(after.get("sha") or "").lower() if isinstance(after, dict) else ""
    if observed != expected_sha:
        raise error("devplatform_head_mismatch", "GitLab HEAD changed or is unavailable after approval readback",
                    expected_sha=expected_sha, observed_sha=observed or None)
    if isinstance(output, dict):
        output["approvals"] = approvals
        output["mr"] = after
    return any(
        isinstance(entry, dict) and isinstance(entry.get("user"), dict)
        and entry["user"].get("username") == actor and entry["user"].get("id") == wanted_id
        for entry in approvals.get("approved_by", [])
    )
