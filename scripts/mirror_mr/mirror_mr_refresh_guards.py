"""Fail-closed guards shared by refresh CLI, importer, and Lenovo export.

Covers alias-aware output paths, PR destination identity, discussion scope
verification, and confirmed partial-progress accounting.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from mirror_mr_common import DETAIL_MAX, Stop
from dell_lan_common import canonical_identity, containment, inside
from dell_lan_paths import _UnprovablePath

DISCUSSION_COUNTS = ("create", "add_reply", "update", "delete", "hide",
                     "restore", "noop")
SUMMARY_MODES = {"open": "open-only", "review": "review", "none": "none"}


def path_inside(path, root) -> bool:
    try:
        if inside(path, root):
            return True
        return containment(path, root) is not False
    except (OSError, RuntimeError, ValueError):
        return True


def path_usage_error(mirror, state_path, receipt_path, map_path):
    """Return a usage detail when output paths alias or lie inside mirror."""

    for label, path in (("state", state_path), ("receipt", receipt_path),
                        ("discussion-map", map_path)):
        if path_inside(path, mirror):
            return f"{label} must stay outside the mirror"
    seen: dict[str, str] = {}
    try:
        for label, path in (("state", state_path), ("receipt", receipt_path),
                            ("discussion-map", map_path)):
            identity = canonical_identity(path)
            if identity in seen:
                return f"{label} must be distinct from {seen[identity]}"
            seen[identity] = label
    except (OSError, RuntimeError, ValueError, _UnprovablePath) as error:
        return f"output path cannot be resolved: {error}"[:DETAIL_MAX]
    return None


def parse_pr_url(url) -> tuple[str, str, int]:
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError as error:
        raise ValueError(f"PR URL is invalid: {error}")
    if parts.scheme != "https" or parts.username or parts.password \
            or not parts.hostname:
        raise ValueError("PR URL must be credential-free https")
    segments = [part for part in parts.path.split("/") if part]
    if len(segments) != 4 or segments[2] != "pull":
        raise ValueError("PR URL must name <owner>/<repo>/pull/<number>")
    number = segments[3]
    if not number.isdigit() or number.startswith("0"):
        raise ValueError("PR number is not a positive integer")
    return (parts.hostname.lower(), f"{segments[0]}/{segments[1]}", int(number))


def validate_pr_destination(record: dict, repo: str, *,
                            expected_number: int | None = None,
                            expected_host: str | None = None) -> int:
    if not isinstance(record, dict):
        raise Stop("pr-conflict", detail="GitHub PR record is not an object")
    url = str(record.get("url") or "")
    try:
        host, target_repo, number = parse_pr_url(url)
    except ValueError as error:
        raise Stop("pr-conflict", detail=str(error)[:DETAIL_MAX])
    if target_repo.lower() != str(repo).lower():
        raise Stop("pr-conflict", detail=(
            f"PR URL {url} is not in mirror {repo}"))
    if expected_host and host != expected_host.lower():
        raise Stop("pr-conflict", detail=(
            f"PR URL {url} is not on {expected_host}"))
    if expected_number is not None and number != int(expected_number):
        raise Stop("pr-conflict", detail=(
            f"PR URL {url} is #{number}, expected #{int(expected_number)}"))
    raw_number = record.get("number")
    if raw_number is None:
        raise Stop("pr-conflict",
                   detail=f"PR record has no number for URL {url}")
    try:
        record_number = int(raw_number)
    except (TypeError, ValueError):
        raise Stop("pr-conflict", detail=(
            f"PR number is not an integer: {raw_number!r}"))
    if isinstance(raw_number, bool) or record_number != number:
        raise Stop("pr-conflict", detail=(
            f"PR record number {raw_number!r} disagrees with URL {url}"))
    return number


def validate_saved_pr_state(state: dict, mirror_repo: str) -> str | None:
    saved_repo = state.get("mirrorRepo")
    if saved_repo is not None \
            and str(saved_repo).lower() != str(mirror_repo).lower():
        raise Stop("state-mismatch", detail=(
            f"state names mirror {saved_repo}, mapping resolves {mirror_repo}"))
    pr_url = state.get("prUrl")
    pr_number = state.get("prNumber")
    if not pr_url:
        if pr_number is not None:
            raise Stop("state-mismatch",
                       detail="state names a PR number without a URL")
        return None
    try:
        host, repo, url_number = parse_pr_url(pr_url)
    except ValueError as error:
        raise Stop("state-mismatch", detail=str(error)[:DETAIL_MAX])
    if repo.lower() != str(mirror_repo).lower():
        raise Stop("state-mismatch", detail=(
            f"state PR URL {pr_url} is not in mirror {mirror_repo}"))
    if pr_number is None:
        raise Stop("state-mismatch", detail="state PR URL has no pinned number")
    try:
        number = int(pr_number)
    except (TypeError, ValueError):
        raise Stop("state-mismatch",
                   detail="state PR number is not an integer")
    if isinstance(pr_number, bool) or number != url_number:
        raise Stop("state-mismatch", detail=(
            f"state PR number {pr_number!r} disagrees with URL {pr_url}"))
    return host


def validate_map_pr(map_data: dict, pr_number: int | None,
                    mr_iid: int | None = None) -> None:
    for raw_entity in (map_data or {}).get("entities", []):
        if not isinstance(raw_entity, dict):
            continue
        raw_pr = raw_entity.get("github_pr_number")
        try:
            entity_pr = int(raw_pr)
        except (TypeError, ValueError):
            entity_pr = None
        if isinstance(raw_pr, bool) or pr_number is None \
                or entity_pr != int(pr_number):
            target = ("no existing PR" if pr_number is None
                      else f"PR #{int(pr_number)}")
            raise Stop("discussion-map-pr-mismatch", detail=(
                f"discussion mapping targets GitHub PR #{raw_pr}, "
                f"refusing to apply to {target}"))
        raw_iid = raw_entity.get("gitlab_mr_iid")
        if mr_iid is not None and raw_iid is not None:
            try:
                entity_iid = int(raw_iid)
            except (TypeError, ValueError):
                entity_iid = None
            if isinstance(raw_iid, bool) or entity_iid != int(mr_iid):
                raise Stop("discussion-map-mr-mismatch", detail=(
                    f"discussion mapping targets MR {raw_iid}, "
                    f"refusing to apply to MR !{int(mr_iid)}"))


def validate_pr_identity(record: dict, mr_url: str, map_data: dict, *,
                         mr_iid: int | None = None) -> None:
    number = int(record.get("number") or 0)
    state = str(record.get("state") or "open").lower()
    if state not in ("open", "opened"):
        raise Stop("pr-conflict",
                   detail=f"PR #{number} is {record.get('state')}")
    marker = f"Mirror of {mr_url}"
    lines = str(record.get("body") or "").splitlines()
    if not lines or lines[0] != marker:
        raise Stop("pr-conflict", detail=(
            f"PR #{number} body marker is not exactly {marker!r}"))
    validate_map_pr(map_data, number, mr_iid)


def validate_discussion_scope(exported: dict, expected: str) -> str:
    if expected not in SUMMARY_MODES:
        raise Stop("usage", code=2, detail="unknown discussion scope")
    raw = exported.get("discussionsMode")
    if not isinstance(raw, str) or raw not in SUMMARY_MODES:
        raise Stop("export-malformed",
                   detail="sealed export must echo discussionsMode")
    if raw != expected:
        raise Stop("export-malformed", detail=(
            f"sealed discussionsMode {raw} != requested {expected}"))
    if raw == "none":
        if "discussions" in exported:
            raise Stop("export-malformed",
                       detail="sealed export includes discussions for mode none")
        return "none"
    if not isinstance(exported.get("discussions"), list):
        raise Stop("export-malformed",
                   detail="sealed discussions is not an array")
    return SUMMARY_MODES[raw]


def refresh_request_scope(request: dict) -> str | None:
    if request.get("mode") == "refresh":
        mode = request.get("discussions")
        if mode not in SUMMARY_MODES:
            raise Stop("request-malformed",
                       detail="refresh request must name discussions scope")
        include = request.get("includeDiscussions")
        if not isinstance(include, bool) or include != (mode != "none"):
            raise Stop("request-malformed",
                       detail="includeDiscussions disagrees with discussions")
        return mode
    if "discussions" in request or "includeDiscussions" in request:
        raise Stop("request-malformed",
                   detail="discussions scope requires refresh mode")
    return None


def build_summary_from(result: dict | None, *, meta: dict, pr: dict,
                       state: dict, exported: dict, mode: str,
                       counts: dict | None, changed: bool,
                       partial_failure: str | None = None,
                       pending_counts: dict | None = None,
                       discussions_skipped: bool = False) -> dict:
    from mirror_mr_summary import build_summary
    result = result or {}
    return build_summary(
        mr_iid=meta["iid"], mr_url=state["mrUrl"],
        pr_number=int(pr.get("number") or 0),
        pr_url=str(pr.get("url") or state.get("prUrl") or ""),
        base={"branch": state["targetBranch"], "sha": state["targetSha"],
              "updated": bool(state.get("baseUpdated"))},
        head={"branch": state["sourceBranch"], "sha": state["sourceSha"],
              "updated": bool(state.get("headUpdated"))},
        title=str(state.get("title") or ""),
        description=str(state.get("description") or ""),
        draft=bool(state.get("draft")),
        open_discussions=int(result.get("openDiscussions", 0)),
        open_notes=int(result.get("openNotes", 0)),
        outdated_copies=int(result.get("outdatedCopies", 0)),
        local_preserved=int(result.get("localPreserved", 0)),
        discussions_mode=mode, counts=counts, changed=changed,
        partial_failure=partial_failure, pending_counts=pending_counts,
        discussions_skipped=discussions_skipped)


def observed_snapshot(observed: dict) -> dict:
    keys = ("status", "title", "description", "draft", "sourceBranch",
            "targetBranch", "sourceSha", "targetSha", "fileLines")
    return {key: observed.get(key) for key in keys}


def require_same_snapshot(before: dict, after: dict) -> None:
    first, second = observed_snapshot(before), observed_snapshot(after)
    changed = [key for key in first if first[key] != second[key]]
    if changed:
        raise Stop("mr-moved", detail=(
            f"MR changed during export ({', '.join(changed)}); "
            "re-read before any retry"))


def work_snapshot(plan: dict) -> dict:
    fields = ("state", "github_comment_id", "content_hash", "outdated",
              "rendered_hash", "last_synced_at", "source_revision")
    return {key: {field: entity.get(field) for field in fields}
            for key, entity in plan["work"].items()}


def _action_confirmed(action: dict, entity: dict, before: dict) -> bool:
    op = action.get("op")
    if op in ("create", "add_reply"):
        return (entity.get("state") == "active"
                and entity.get("github_comment_id") is not None
                and entity.get("rendered_hash") is not None
                and (before.get("state") != "active"
                     or before.get("rendered_hash")
                     != entity.get("rendered_hash")))
    if op == "update":
        return (entity.get("state") == "active"
                and entity.get("content_hash") == action.get("content_hash")
                and bool(entity.get("outdated")) == bool(action.get("outdated"))
                and (before.get("content_hash") != entity.get("content_hash")
                     or bool(before.get("outdated"))
                     != bool(entity.get("outdated"))))
    if op == "delete":
        return (entity.get("state") == "deleted"
                and before.get("state") != "deleted")
    if op == "hide":
        return (entity.get("state") == "hidden"
                and before.get("state") != "hidden")
    if op == "restore":
        return (entity.get("state") == "active"
                and (before.get("state") != "active"
                     or before.get("github_comment_id")
                     != entity.get("github_comment_id")
                     or before.get("content_hash")
                     != entity.get("content_hash")
                     or bool(before.get("outdated"))
                     != bool(entity.get("outdated"))))
    return False


def confirmed_progress(plan: dict, before: dict) -> tuple[dict, dict]:
    confirmed = {name: 0 for name in DISCUSSION_COUNTS}
    blocked = False
    for action in plan.get("actions", []):
        op = action.get("op")
        done = op == "noop" or _action_confirmed(
            action, plan["work"].get(action.get("key"), {}),
            before.get(action.get("key"), {}))
        if done and not blocked:
            if op in confirmed:
                confirmed[op] += 1
        else:
            blocked = True
    planned = plan.get("counts") or {}
    pending = {name: max(0, int(planned.get(name, 0)) - confirmed[name])
               for name in DISCUSSION_COUNTS}
    return confirmed, pending


def source_totals(plan: dict) -> dict:
    return {"openDiscussions": int(plan.get("open_discussions", 0)),
            "openNotes": int(plan.get("open_notes", 0)),
            "outdatedCopies": int(plan.get("outdated_copies", 0)),
            "localPreserved": 0}
