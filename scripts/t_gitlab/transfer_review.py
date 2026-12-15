"""Plan and safely transfer approved GitHub PR review comments to a GitLab MR."""

from __future__ import annotations

from typing import Any

from . import SCHEMA_VERSION
from .core_write import comment_line
from .diff_parser import HUNK_HEADER_RE, _norm_path, resolve_new_side_position
from .gitlab_client import GitLabClient
from .models import (
    EXIT_BLOCKED,
    EXIT_INCOMPLETE,
    EXIT_INVALID,
    EXIT_OK,
    EXIT_UNKNOWN_MUTATION,
    TGitlabError,
    build_next_actions,
    parse_mr_url,
)
from .transfer_review_input import load_review_input
from .transfer_review_rules import (
    ACTION_LABELS,
    _counts_en,
    _counts_ru,
    classify_response,
    desired_body_for,
    find_github_links,
    format_summary_report,
    is_agent_service_message,
    render_table,
    validate_transfer_content,
)


def _scan_notes(client: GitLabClient, ident: dict[str, Any]) -> list[dict[str, Any]]:
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
    if not paged["completeness"]["comprehensive"]:
        raise TGitlabError(
            "transfer_discussions_incomplete",
            "Cannot check existing GitLab discussions: incomplete pagination",
            exit_code=EXIT_INCOMPLETE,
            details=paged["completeness"],
        )
    notes: list[dict[str, Any]] = []
    for disc in paged["items"]:
        if not isinstance(disc, dict):
            continue
        for note in disc.get("notes") or []:
            if not isinstance(note, dict) or note.get("system"):
                continue
            pos = note.get("position") if isinstance(note.get("position"), dict) else None
            author = (note.get("author") or {}).get("username") if isinstance(note.get("author"), dict) else None
            notes.append(
                {
                    "id": note.get("id"),
                    "body": str(note.get("body") or ""),
                    "position": pos,
                    "author": author,
                    "discussion_id": disc.get("id"),
                }
            )
    return notes


def _note_matches(note: dict[str, Any], row: dict[str, Any]) -> bool:
    if str(note.get("body") or "") != str(row.get("body") or ""):
        return False
    pos = note.get("position")
    expects_position = bool(row.get("path")) or row.get("new_line") is not None
    if expects_position:
        if not isinstance(pos, dict):
            return False
        if _norm_path(str(pos.get("new_path") or pos.get("old_path") or "")) != _norm_path(str(row.get("path") or "")):
            return False
        if pos.get("new_line") != row.get("new_line"):
            return False
    elif isinstance(pos, dict):
        return False
    return True


def _matching_notes(notes: list[dict[str, Any]], row: dict[str, Any]) -> list[dict[str, Any]]:
    return [note for note in notes if _note_matches(note, row)]


def _build_rows(comments: list[dict[str, Any]], notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for comment in comments:
        base = classify_response(comment.get("response"))
        desired = desired_body_for(comment, base)
        matches = _matching_notes(notes, {"body": desired, "path": comment["path"], "new_line": comment["new_line"]}) if base in ("transfer_verbatim", "rewrite_and_transfer") else []
        action = "already_published" if base in ("transfer_verbatim", "rewrite_and_transfer") and matches else base
        issues = validate_transfer_content(comment, desired, action=action) if action in ("transfer_verbatim", "rewrite_and_transfer") else []
        response_display = comment.get("response") if comment.get("response") not in (None, "") else "Нет ответа"
        rows.append(
            {
                "comment": comment["id"],
                "id": comment["id"],
                "response": response_display,
                "raw_response": comment.get("response"),
                "action": action,
                "action_label": ACTION_LABELS[action],
                "body": desired,
                "path": comment["path"],
                "new_line": comment["new_line"],
                "existing_note_ids": [note.get("id") for note in matches],
                "duplicates": max(0, len(matches) - 1),
                "blocked": bool(issues),
                "issues": issues,
                "reason": issues[0]["reason"] if issues else None,
                "status": action,
                "published": False,
                "confirmed": False,
                "note_id": None,
                "discussion_id": None,
                "note_url": None,
                "author": None,
            }
        )
    return rows


def _new_side_line_text(diff_text: str, target_line: int) -> str | None:
    in_hunk = False
    old_ln = new_ln = old_rem = new_rem = 0
    for raw_line in diff_text.splitlines():
        match = HUNK_HEADER_RE.match(raw_line)
        if match:
            in_hunk = True
            old_ln = int(match.group(1))
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_ln = int(match.group(3))
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            continue
        if not in_hunk:
            continue
        if raw_line.startswith("\\ No newline at end of file"):
            continue
        if raw_line.startswith("+"):
            if new_ln == target_line:
                return raw_line[1:]
            new_ln += 1
            new_rem = max(0, new_rem - 1)
        elif raw_line.startswith("-"):
            old_ln += 1
            old_rem = max(0, old_rem - 1)
        elif raw_line.startswith(" ") or (raw_line == "" and old_rem > 0 and new_rem > 0):
            if new_ln == target_line:
                return raw_line[1:] if raw_line.startswith(" ") else ""
            old_ln += 1
            new_ln += 1
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
        else:
            in_hunk = False
    return None


def _freshness_preflight(
    client: GitLabClient,
    ident: dict[str, Any],
    expected_sha: str,
    comments: list[dict[str, Any]],
) -> None:
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"
    mr = client.get(host, mr_path)
    observed_sha = str((mr or {}).get("sha") or "").lower()
    if not observed_sha:
        raise TGitlabError("mr_unavailable", f"MR !{iid} head SHA unavailable", exit_code=EXIT_BLOCKED)
    if observed_sha != expected_sha:
        raise TGitlabError(
            "transfer_review_sha_drift",
            f"MR head SHA changed before transfer: expected {expected_sha}, observed {observed_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": expected_sha, "observed_sha": observed_sha},
            next_actions=[{"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Re-read the updated MR diff and line positions", "args": {"url": canonical}}],
        )
    diff_refs = (mr or {}).get("diff_refs") or {}
    diffs_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/diffs?unidiff=true")
    if not diffs_paged["completeness"]["comprehensive"]:
        raise TGitlabError("transfer_review_diff_incomplete", "Cannot verify line freshness: incomplete diff pagination", exit_code=EXIT_INCOMPLETE, details=diffs_paged["completeness"])
    mr_after = client.get(host, mr_path)
    after_sha = str((mr_after or {}).get("sha") or "").lower()
    after_refs = (mr_after or {}).get("diff_refs") or {}
    if after_sha != observed_sha or after_refs != diff_refs:
        raise TGitlabError(
            "transfer_review_sha_drift",
            f"MR revision moved while reading diff: expected {observed_sha}, observed {after_sha or observed_sha}",
            exit_code=EXIT_BLOCKED,
            details={"expected_sha": expected_sha, "observed_sha": after_sha or observed_sha},
        )
    for comment in comments:
        comment_sha = comment.get("expected_sha")
        if comment_sha and comment_sha != expected_sha:
            raise TGitlabError(
                "transfer_review_sha_drift",
                f"Comment {comment['id']} was reviewed at {comment_sha}, expected MR head {expected_sha}",
                exit_code=EXIT_BLOCKED,
                details={"comment": comment["id"], "expected_sha": expected_sha, "comment_sha": comment_sha},
            )
        try:
            resolve_new_side_position(
                diffs=diffs_paged["items"],
                diff_refs=diff_refs,
                target_path=str(comment["path"]),
                new_line=int(comment["new_line"]),
                mr_url=canonical,
            )
        except TGitlabError as exc:
            raise TGitlabError(
                "transfer_review_line_drift",
                f"Line freshness check failed for {comment['id']}: {exc.message}",
                exit_code=EXIT_BLOCKED,
                details={"comment": comment["id"], "path": comment["path"], "new_line": comment["new_line"], "cause": exc.code},
                next_actions=exc.next_actions,
            ) from exc
        if comment.get("line_text") is not None:
            want = _norm_path(str(comment["path"]))
            item = next(
                (d for d in diffs_paged["items"] if isinstance(d, dict) and _norm_path(str(d.get("new_path") or d.get("old_path") or "")) == want),
                None,
            )
            actual = _new_side_line_text(str((item or {}).get("diff") or ""), int(comment["new_line"])) if item else None
            if actual != comment["line_text"]:
                raise TGitlabError(
                    "transfer_review_line_drift",
                    f"Line content changed for {comment['id']} at {comment['path']}:{comment['new_line']}",
                    exit_code=EXIT_BLOCKED,
                    details={
                        "comment": comment["id"],
                        "path": comment["path"],
                        "new_line": comment["new_line"],
                        "expected_line_text": comment["line_text"],
                        "observed_line_text": actual,
                    },
                )


def _next_action_retry(pr: int) -> dict[str, Any]:
    return {
        "kind": "retry",
        "command": f"t-gitlab transfer-review --pr {pr} --apply",
        "reason": "Re-run apply; GitLab is read first and only missing comments are sent",
        "args": {"pr": pr, "apply": True},
    }


def run_transfer_review(
    client: GitLabClient,
    params: dict[str, Any],
    *,
    plan_only: bool = False,
) -> tuple[dict[str, Any], int]:
    snapshot = load_review_input(params)
    ident = parse_mr_url(snapshot["mr_url"])
    notes = _scan_notes(client, ident)
    rows = _build_rows(snapshot["comments"], notes)
    rejected_after_rescan = [{"comment": row["comment"], "action": row["action"], "issues": row["issues"]} for row in rows if row["blocked"]]
    if rejected_after_rescan:
        raise TGitlabError(
            "transfer_review_rejected",
            f"{len(rejected_after_rescan)} approved comment(s) failed mandatory content safety checks after rescan",
            exit_code=EXIT_BLOCKED,
            details={"rejected": rejected_after_rescan},
        )
    table = render_table(rows)
    if plan_only:
        agreed = sum(1 for row in rows if row["action"] in ("transfer_verbatim", "rewrite_and_transfer", "already_published"))
        already = sum(1 for row in rows if row["action"] == "already_published")
        duplicates = sum(int(row.get("duplicates") or 0) for row in rows)
        ru = _counts_ru(agreed, already, already, 0, duplicates)
        en = _counts_en(agreed, already, already, 0, duplicates)
        report = format_summary_report(ru)
        return {
            "schema": SCHEMA_VERSION,
            "ok": True,
            "planned": True,
            "command": "transfer-review",
            "pr": snapshot["pr"],
            "mr_url": ident["url"],
            "source": snapshot["source"],
            "table": table,
            "rows": rows,
            "summary": ru,
            "counts": en,
            "summary_report": report,
            "report": report,
            "next_actions": [],
        }, EXIT_OK

    expected_sha = snapshot.get("expected_sha")
    if not expected_sha:
        raise TGitlabError(
            "transfer_expected_sha_missing",
            "--expected-sha or input snapshot expected_sha is required for --apply",
            exit_code=EXIT_INVALID,
        )
    rejected = [{"comment": row["comment"], "action": row["action"], "issues": row["issues"]} for row in rows if row["blocked"]]
    if rejected:
        raise TGitlabError(
            "transfer_review_rejected",
            f"{len(rejected)} approved comment(s) failed mandatory content safety checks",
            exit_code=EXIT_BLOCKED,
            details={"rejected": rejected},
        )
    comments_by_id = {comment["id"]: comment for comment in snapshot["comments"]}
    to_check = [comments_by_id[row["comment"]] for row in rows if row["action"] in ("transfer_verbatim", "rewrite_and_transfer")]
    _freshness_preflight(client, ident, expected_sha, to_check)
    notes = _scan_notes(client, ident)
    rows = _build_rows(snapshot["comments"], notes)
    rejected_after_rescan = [{"comment": row["comment"], "action": row["action"], "issues": row["issues"]} for row in rows if row["blocked"]]
    if rejected_after_rescan:
        raise TGitlabError(
            "transfer_review_rejected",
            f"{len(rejected_after_rescan)} approved comment(s) failed mandatory content safety checks after rescan",
            exit_code=EXIT_BLOCKED,
            details={"rejected": rejected_after_rescan},
        )
    for row in rows:
        if row["action"] == "exclude":
            row["status"] = "excluded"
        elif row["action"] == "leave_pending":
            row["status"] = "leave_pending"
        elif row["action"] == "already_published":
            row["status"] = "already_published"
        else:
            row["status"] = "pending_retry"
    agreed_rows = [row for row in rows if row["action"] in ("transfer_verbatim", "rewrite_and_transfer", "already_published")]
    send_rows = [row for row in rows if row["action"] in ("transfer_verbatim", "rewrite_and_transfer")]
    errors: list[dict[str, Any]] = []
    posted_this_run = 0
    for index, row in enumerate(send_rows):
        try:
            result, code = comment_line(
                client,
                mr_url=ident["url"],
                path=str(row["path"]),
                new_line=int(row["new_line"]),
                expected_sha=expected_sha,
                body=str(row["body"]),
                plan_only=False,
                verbatim=True,
            )
        except TGitlabError as exc:
            row["status"] = "pending_retry"
            row["error_code"] = exc.code
            row["error"] = exc.message
            errors.append({"comment": row["comment"], "error_code": exc.code, "message": exc.message})
            for later in send_rows[index + 1:]:
                later["status"] = "pending_retry"
                later["error_code"] = "not_attempted_after_error"
                later["error"] = "Earlier comment failed; retry checks GitLab before sending anything"
            break
        if code != EXIT_OK or not isinstance(result, dict) or not result.get("verified"):
            row["status"] = "pending_retry"
            row["error_code"] = "comment_line_unconfirmed"
            row["error"] = "Comment publication was not verified"
            errors.append({"comment": row["comment"], "error_code": "comment_line_unconfirmed", "message": row["error"]})
            for later in send_rows[index + 1:]:
                later["status"] = "pending_retry"
                later["error_code"] = "not_attempted_after_error"
                later["error"] = "Earlier comment failed; retry checks GitLab before sending anything"
            break
        row["status"] = "confirmed"
        row["published"] = True
        row["confirmed"] = True
        row["verified"] = True
        row["posted_this_run"] = True
        row["note_id"] = result.get("note_id")
        row["discussion_id"] = result.get("discussion_id")
        row["note_url"] = result.get("note_url")
        row["author"] = result.get("author")
        posted_this_run += 1

    final_notes: list[dict[str, Any]] | None = None
    try:
        final_notes = _scan_notes(client, ident)
    except TGitlabError as exc:
        errors.append({"comment": "*", "error_code": exc.code, "message": exc.message})
    duplicate_count = 0
    for row in agreed_rows:
        if final_notes is not None:
            matches = _matching_notes(final_notes, row)
            duplicate_count += max(0, len(matches) - 1)
            if matches:
                row["confirmed"] = True
                row["published"] = True
                row["note_id"] = row.get("note_id") or matches[0].get("id")
                row["discussion_id"] = row.get("discussion_id") or matches[0].get("discussion_id")
                if row["action"] == "already_published":
                    row["status"] = "already_published"
                    row["existing_note_ids"] = [note.get("id") for note in matches]
                else:
                    row["status"] = "confirmed"
            else:
                row["confirmed"] = False
                row["published"] = False
                row["status"] = "pending_retry"
                if not row.get("error_code"):
                    row["error_code"] = "readback_missing"
                    row["error"] = "Comment was not observed on final GitLab readback"
                    errors.append({"comment": row["comment"], "error_code": "readback_missing", "message": row["error"]})
        else:
            if row["action"] == "already_published":
                row["confirmed"] = True
                row["published"] = True
            duplicate_count += int(row.get("duplicates") or 0)
    confirmed_count = sum(1 for row in agreed_rows if row.get("confirmed"))
    agreed = len(agreed_rows)
    pending = agreed - confirmed_count
    ru = _counts_ru(agreed, confirmed_count, confirmed_count, pending, duplicate_count)
    en = _counts_en(agreed, confirmed_count, confirmed_count, pending, duplicate_count)
    report = format_summary_report(ru)
    ok = pending == 0
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "ok": ok,
        "partial": not ok,
        "applied": True,
        "command": "transfer-review",
        "pr": snapshot["pr"],
        "mr_url": ident["url"],
        "expected_sha": expected_sha,
        "source": snapshot["source"],
        "table": render_table(rows),
        "rows": rows,
        "summary": ru,
        "counts": en,
        "summary_report": report,
        "report": report,
        "duplicates": duplicate_count,
        "posted_this_run": posted_this_run,
        "readback_verified": confirmed_count,
        "errors": errors,
        "next_actions": build_next_actions([] if ok else [_next_action_retry(snapshot["pr"])]),
    }
    if not ok:
        payload["exit_code"] = EXIT_UNKNOWN_MUTATION
        payload["error"] = {
            "code": "transfer_review_partial",
            "message": f"{pending} approved comment(s) still need a retry",
            "hint": "Re-run the same --apply command; GitLab is read first and only missing comments are sent",
            "details": {"pending_comment_ids": [row["comment"] for row in agreed_rows if not row.get("confirmed")]},
        }
        return payload, EXIT_UNKNOWN_MUTATION
    return payload, EXIT_OK
