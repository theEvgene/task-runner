"""Read-only GitLab discovery, snapshots and readiness for auto-merge."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote

from .core_ci_wait import latest_pipeline_for_sha, pipeline_status_kind
from .core_merge import MERGEABLE_STATES, _native_status
from .devplatform import read_approvals
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    SHA_RE,
    TGitlabError,
    parse_mr_url,
)
from .overview_readiness import MERGE_BLOCKERS, parse_approvers
from .remediation_guard import discussion_digest

DEFAULT_HOST = "gitlab.tcsbank.ru"
MAX_THREADS = 1000
MAX_NOTES = 10000
CONFLICT_STATES = {"conflict", "cannot_be_merged", "cannot_be_merged_recheck"}
KNOWN_NATIVE = (
    set(MERGE_BLOCKERS)
    | set(MERGEABLE_STATES)
    | CONFLICT_STATES
    | {"need_rebase", "behind"}
)


def _error(code: str, message: str, *, exit_code: int = EXIT_BLOCKED, **details: Any) -> TGitlabError:
    return TGitlabError(code, message, exit_code=exit_code, details=dict(details))


def config_values(config: Any) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise _error("auto_config_invalid", "Auto-merge configuration is unavailable")
    host = config.get("host")
    project = config.get("project")
    target = config.get("target_branch")
    uid = config.get("user_id")
    if not isinstance(host, str) or not host.strip():
        raise _error("auto_config_invalid", "Auto-merge host is missing")
    if not isinstance(project, str) or not unquote(project).strip("/"):
        raise _error("auto_config_invalid", "Auto-merge project is missing")
    if not isinstance(target, str) or not target.strip():
        raise _error("auto_config_invalid", "Auto-merge target_branch is missing")
    if type(uid) is not int or uid <= 0:
        raise _error("auto_config_invalid", "Pinned GitLab user_id is missing")
    return {
        "host": host.strip().lower(),
        "project": unquote(project).strip("/"),
        "target_branch": target.strip(),
        "user_id": uid,
    }


def user_id(host: str, client: GitLabClient | None = None) -> int:
    """Verify and return the active Lenovo GitLab user id for the given host."""
    cli = client if client is not None else GitLabClient()
    user = cli.get(host, "/user")
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise _error("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab user")
    return user["id"]


def active_user(client: GitLabClient, host: str, expected_id: int) -> dict[str, Any]:
    user = client.get(host, "/user")
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise _error("gitlab_user_unconfirmed", "Could not verify active Lenovo GitLab user")
    if user["id"] != expected_id:
        raise _error(
            "auto_user_mismatch",
            f"Active GitLab user {user['id']} does not match pinned user_id {expected_id}",
            expected_user_id=expected_id,
            observed_user_id=user["id"],
        )
    name = user.get("username")
    return {"id": user["id"], "username": name.strip() if isinstance(name, str) and name.strip() else None}


def discover(client: GitLabClient, config: dict[str, Any]) -> list[str]:
    """Paginated list of all own opened MR URLs (including Draft), any target branch."""
    cfg = config_values(config)
    host, project, uid = cfg["host"], cfg["project"], cfg["user_id"]
    active_user(client, host, uid)
    encoded = quote(project, safe="")
    path = f"/projects/{encoded}/merge_requests?state=opened&scope=all&author_id={uid}"
    paged = client.paginate(host, path)
    if not isinstance(paged, dict):
        raise _error("discovery_incomplete", "MR discovery returned no pagination envelope", exit_code=EXIT_INCOMPLETE)
    completeness = paged.get("completeness")
    if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
        raise _error(
            "discovery_incomplete",
            "MR discovery pagination was incomplete",
            exit_code=EXIT_INCOMPLETE,
            completeness=completeness if isinstance(completeness, dict) else None,
        )
    items = paged.get("items")
    if not isinstance(items, list):
        raise _error("discovery_incomplete", "MR discovery items are unreadable", exit_code=EXIT_INCOMPLETE)
    urls: list[str] = []
    seen: set[str] = set()
    for row in items:
        author = row.get("author") if isinstance(row, dict) else None
        if not isinstance(author, dict) or type(author.get("id")) is not int:
            raise _error("discovery_incomplete", "Discovered MR author identity is unreadable", exit_code=EXIT_INCOMPLETE)
        state = row.get("state")
        target = row.get("target_branch")
        web_url = row.get("web_url")
        if not isinstance(state, str) or not isinstance(target, str) or not isinstance(web_url, str) or not web_url.strip():
            raise _error("discovery_incomplete", "Discovered MR metadata is incomplete", exit_code=EXIT_INCOMPLETE)
        if state != "opened" or author["id"] != uid:
            continue
        try:
            ident = parse_mr_url(web_url)
        except TGitlabError as exc:
            raise _error("discovery_incomplete", "Discovered MR URL is invalid", exit_code=EXIT_INCOMPLETE) from exc
        if ident["host"] != host or ident["project"] != project:
            raise _error("discovery_incomplete", "Discovered MR is outside the configured host/project", exit_code=EXIT_INCOMPLETE)
        if ident["url"] not in seen:
            seen.add(ident["url"])
            urls.append(ident["url"])
    return urls


def read_mr(client: GitLabClient, host: str, project: str, iid: int) -> dict[str, Any]:
    mr = client.get(host, f"/projects/{project}/merge_requests/{iid}")
    raw = mr.get("sha") if isinstance(mr, dict) else None
    if not isinstance(raw, str) or not SHA_RE.fullmatch(raw.lower()):
        raise _error("mr_unavailable", f"MR !{iid} metadata or head SHA unavailable")
    return mr


def read_thread_snapshot(client: GitLabClient, host: str, project: str, iid: int) -> dict[str, dict[str, str]]:
    """Disk-free bounded digests of all resolvable threads.

    ``all`` covers every resolvable discussion (open or resolved) so concurrent
    comments or edits can be detected even after a thread becomes resolved.
    ``open`` contains only discussions with at least one unresolved resolvable
    note; resolved threads disappear from it on readback.
    """
    paged = client.paginate(host, f"/projects/{project}/merge_requests/{iid}/discussions")
    if not isinstance(paged, dict):
        raise _error("threads_incomplete", "Discussions pagination returned no envelope", exit_code=EXIT_INCOMPLETE)
    completeness = paged.get("completeness")
    if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
        raise _error("threads_incomplete", "Discussions pagination was incomplete", exit_code=EXIT_INCOMPLETE)
    items = paged.get("items")
    if not isinstance(items, list) or len(items) > MAX_THREADS:
        raise _error("threads_incomplete", "Discussions pagination is malformed or exceeds bounds", exit_code=EXIT_INCOMPLETE)
    all_digests: dict[str, str] = {}
    open_threads: dict[str, str] = {}
    total_notes = 0
    for disc in items:
        if not isinstance(disc, dict) or not isinstance(disc.get("id"), str) or not disc["id"].strip():
            raise _error("discussion_unreadable", "Discussion identity is unavailable")
        notes = disc.get("notes")
        if not isinstance(notes, list) or not notes:
            raise _error("discussion_unreadable", "Discussion notes are unavailable")
        total_notes += len(notes)
        if total_notes > MAX_NOTES:
            raise _error("threads_incomplete", "Discussions exceed the bounded note limit", exit_code=EXIT_INCOMPLETE)
        resolvable = []
        for note in notes:
            if not isinstance(note, dict):
                raise _error("discussion_unreadable", "Discussion note is unreadable")
            if "resolvable" in note and type(note["resolvable"]) is not bool:
                raise _error("discussion_unreadable", "Discussion note resolvability is invalid")
            if note.get("resolvable") is True:
                resolvable.append(note)
        if not resolvable:
            continue
        if disc["id"] in all_digests:
            raise _error("discussion_unreadable", "Duplicate discussion identity")
        digest = discussion_digest(disc)
        for note in resolvable:
            if type(note.get("resolved")) is not bool:
                raise _error("discussion_state_unreadable", "Discussion resolved state is incomplete")
        all_digests[disc["id"]] = digest
        if any(note["resolved"] is False for note in resolvable):
            open_threads[disc["id"]] = digest
    return {"open": open_threads, "all": all_digests}


def _approved(
    client: GitLabClient,
    host: str,
    project: str,
    iid: int,
    sha: str,
    mr: dict[str, Any],
    active: dict[str, Any],
    own: bool,
) -> bool:
    if not own:
        return False
    try:
        approvals = read_approvals(client, host, project, iid, sha)
        names, valid = parse_approvers(approvals)
        if not isinstance(approvals, dict) or not valid or not names:
            return False
        if "approvals_left" in approvals:
            left = approvals["approvals_left"]
            if type(left) is not int or left != 0:
                return False
        rules_raw = client.get(host, f"/projects/{project}/merge_requests/{iid}/approval_state")
        rules = rules_raw.get("rules") if isinstance(rules_raw, dict) else None
        if not isinstance(rules, list):
            return False
        for rule in rules:
            if (
                not isinstance(rule, dict)
                or not isinstance(rule.get("name"), str)
                or type(rule.get("approvals_required")) is not int
                or rule["approvals_required"] < 0
                or type(rule.get("approved")) is not bool
            ):
                return False
            if rule["approvals_required"] > 0 and rule["approved"] is not True:
                return False
        author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
        author_name = author.get("username") if isinstance(author.get("username"), str) else None
        active_name = active.get("username")
        excluded_ids = {
            value for value in (author.get("id"), active.get("id")) if type(value) is int
        }
        excluded_names = {
            name for name in (author_name, active_name) if isinstance(name, str) and name
        }
        entries = approvals.get("approved_by") if isinstance(approvals, dict) else None
        if not isinstance(entries, list):
            return False
        for entry in entries:
            user = entry.get("user") if isinstance(entry, dict) else None
            if not isinstance(user, dict):
                return False
            approver_id = user.get("id")
            approver_name = user.get("username")
            has_id = type(approver_id) is int
            has_name = isinstance(approver_name, str) and bool(approver_name)
            if has_id and approver_id in excluded_ids:
                continue
            if has_name and approver_name in excluded_names:
                continue
            if (has_id and excluded_ids) or (has_name and excluded_names):
                return True
        return False
    except Exception:
        return False


def _ci_passed(client: GitLabClient, host: str, project: str, iid: int, sha: str) -> bool:
    try:
        pipeline, completeness = latest_pipeline_for_sha(client, host, project, iid, sha)
        if not isinstance(completeness, dict) or completeness.get("comprehensive") is not True:
            return False
        if not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int:
            return False
        pid = pipeline["id"]
        detail = client.get(host, f"/projects/{project}/pipelines/{pid}")
        if not isinstance(detail, dict) or detail.get("id") != pid:
            return False
        if str(detail.get("sha") or "").lower() != sha:
            return False
        return pipeline_status_kind(detail.get("status")) == "passed"
    except Exception:
        return False


def inspect(client: GitLabClient, url: str, config: dict[str, Any]) -> dict[str, Any]:
    cfg = config_values(config)
    ident = parse_mr_url(url)
    host, project, iid = ident["host"], ident["project_encoded"], ident["iid"]
    active = active_user(client, host, cfg["user_id"])
    mr = read_mr(client, host, project, iid)
    sha = str(mr["sha"]).lower()
    state = mr.get("state")
    target = mr.get("target_branch") if isinstance(mr.get("target_branch"), str) else ""
    native = _native_status(mr)
    author = mr.get("author") if isinstance(mr.get("author"), dict) else {}
    author_id = author.get("id")
    author_name = author.get("username") if isinstance(author.get("username"), str) else None
    active_name = active.get("username")
    own = (
        type(author_id) is int
        and author_id == cfg["user_id"]
        and (not author_name or not active_name or author_name == active_name)
    )
    scope_ok = host == cfg["host"] and unquote(ident["project"]).strip("/") == cfg["project"]
    allowed = target == cfg["target_branch"]
    title = str(mr.get("title") or "").lstrip().lower()
    ready = not (mr.get("draft") is True or mr.get("work_in_progress") is True or title.startswith(("draft:", "wip:")))
    has_conflicts = mr.get("has_conflicts")
    conflict_flag_known = has_conflicts is None or type(has_conflicts) is bool
    conflict = has_conflicts is True or native in CONFLICT_STATES
    known_native = native in KNOWN_NATIVE
    no_conflict = not conflict and known_native and conflict_flag_known
    eligible = bool(scope_ok and own and state == "opened" and ready and allowed and no_conflict)
    snapshot = read_thread_snapshot(client, host, project, iid)
    threads = snapshot["open"]
    # Draft or otherwise ineligible MRs skip unnecessary approval reads.
    approved = _approved(client, host, project, iid, sha, mr, active, own) if eligible else False
    ci_passed = _ci_passed(client, host, project, iid, sha)
    need_rebase = state == "opened" and native == "need_rebase"
    mergeable = bool(state == "opened" and native in MERGEABLE_STATES and not conflict and not bool(has_conflicts))
    merged = state == "merged"
    try:
        after = client.get(host, f"/projects/{project}/merge_requests/{iid}")
        after_sha = str(after.get("sha") or "").lower() if isinstance(after, dict) else ""
        after_state = after.get("state") if isinstance(after, dict) else None
        after_target = after.get("target_branch") if isinstance(after, dict) and isinstance(after.get("target_branch"), str) else ""
        after_title = str(after.get("title") or "").lstrip().lower() if isinstance(after, dict) else ""
        after_ready = isinstance(after, dict) and not (
            after.get("draft") is True or after.get("work_in_progress") is True or after_title.startswith(("draft:", "wip:"))
        )
        after_native = _native_status(after) if isinstance(after, dict) else ""
        after_hc = after.get("has_conflicts") if isinstance(after, dict) else None
        after_no_conflict = (
            isinstance(after, dict)
            and after_native in KNOWN_NATIVE
            and (after_hc is None or type(after_hc) is bool)
            and not (after_hc is True or after_native in CONFLICT_STATES)
        )
    except TGitlabError:
        after_sha, after_state, after_target, after_ready, after_native, after_no_conflict = "", None, "", False, "", False
    if (not SHA_RE.fullmatch(after_sha) or not isinstance(after_state, str) or not after_state
            or after_sha != sha or after_state != state or after_target != target
            or after_ready != ready or after_no_conflict != no_conflict or after_native != native):
        valid_after = (
            bool(SHA_RE.fullmatch(after_sha))
            and bool(after_target)
            and isinstance(after_state, str)
            and bool(after_state)
            and (after_state == "merged" or (after_ready == ready and after_no_conflict == no_conflict and after_native == native))
        )
        return {
            "sha": after_sha if valid_after else "",
            "target_branch": after_target if valid_after else "",
            "eligible": False,
            "approved": False,
            "threads": threads if after_state == "merged" else {},
            "all_threads": snapshot["all"] if after_state == "merged" else {},
            "need_rebase": False,
            "ci_passed": False,
            "mergeable": False,
            "merged": valid_after and after_state == "merged",
            **({"transient": True} if after_state != "merged" else {}),
        }
    return {
        "sha": sha,
        "target_branch": target,
        "eligible": eligible,
        "approved": approved,
        "threads": threads,
        "all_threads": snapshot["all"],
        "need_rebase": need_rebase,
        "ci_passed": ci_passed,
        "mergeable": mergeable,
        "merged": merged,
    }
