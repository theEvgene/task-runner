"""Plan and safely transfer approved GitHub PR review comments to a GitLab MR."""

from __future__ import annotations

from typing import Any, Callable

from . import SCHEMA_VERSION
from .core_write import comment_line
from .diff_parser import HUNK_HEADER_RE, _norm_path, resolve_new_side_position
from .gitlab_client import GitLabClient
from .models import (EXIT_BLOCKED, EXIT_INCOMPLETE, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION,
                     TGitlabError, build_next_actions, parse_mr_url, valid_note_id)
from .transfer_review_input import load_review_input
from .transfer_review_rules import (ACTION_LABELS, _counts_en, _counts_ru, classify_response, desired_body_for,
                                    format_summary_report, render_table, validate_transfer_content)

SEND = ("transfer_verbatim", "rewrite_and_transfer")


def _current_actor(client: GitLabClient, host: str) -> tuple[str, int]:
    user = client.get(host, "/user")
    username, uid = (user.get("username"), user.get("id")) if isinstance(user, dict) else (None, None)
    if not isinstance(username, str) or not username or type(uid) is not int or uid < 1:
        raise TGitlabError("gitlab_user_unconfirmed", "Could not verify active GitLab account identity", exit_code=EXIT_BLOCKED)
    return username, uid


def _scan_notes(client: GitLabClient, ident: dict[str, Any]) -> list[dict[str, Any]]:
    host, proj, iid = ident["host"], ident["project_encoded"], ident["iid"]
    paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/discussions")
    if not paged["completeness"]["comprehensive"]:
        raise TGitlabError("transfer_discussions_incomplete", "Cannot check existing GitLab discussions: incomplete pagination",
                           exit_code=EXIT_INCOMPLETE, details=paged["completeness"])
    notes: list[dict[str, Any]] = []
    for disc in paged["items"]:
        if not isinstance(disc, dict):
            continue
        for note in disc.get("notes") or []:
            if not isinstance(note, dict) or note.get("system"):
                continue
            pos = note.get("position") if isinstance(note.get("position"), dict) else None
            author = note.get("author") if isinstance(note.get("author"), dict) else {}
            notes.append({"id": note.get("id"), "body": str(note.get("body") or ""), "position": pos, "author": author.get("username"),
                          "author_id": author.get("id"), "discussion_id": disc.get("id")})
    return notes


def _known_discussion_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _note_identity_mismatch(note: dict[str, Any], *, actor: str | None = None,
                            actor_id: int | None = None, expected_sha: str | None = None) -> str | None:
    author = note.get("author")
    author_id = note.get("author_id")
    if not isinstance(author, str) or not author.strip() or not valid_note_id(author_id):
        return "author"
    if (actor is not None and author != actor) or (actor_id is not None and author_id != actor_id):
        return "author"
    pos = note.get("position")
    if expected_sha is not None and (not isinstance(pos, dict) or str(pos.get("head_sha") or "").lower() != expected_sha.lower()):
        return "revision"
    return None


def _content_matches(note: dict[str, Any], row: dict[str, Any]) -> bool:
    if str(note.get("body") or "") != str(row.get("body") or ""):
        return False
    pos = note.get("position")
    if bool(row.get("path")) or row.get("new_line") is not None:
        if not isinstance(pos, dict) or pos.get("new_line") != row.get("new_line"):
            return False
        if _norm_path(str(pos.get("new_path") or pos.get("old_path") or "")) != _norm_path(str(row.get("path") or "")):
            return False
    elif isinstance(pos, dict):
        return False
    return True


def _note_matches(note: dict[str, Any], row: dict[str, Any], **identity: Any) -> bool:
    if not _content_matches(note, row):
        return False
    if not valid_note_id(note.get("id")) or not _known_discussion_id(note.get("discussion_id")):
        return False
    return _note_identity_mismatch(note, **identity) is None


def _matching_notes(notes: list[dict[str, Any]], row: dict[str, Any], **identity: Any) -> list[dict[str, Any]]:
    return [note for note in notes if _note_matches(note, row, **identity)]


def _mismatch_reason(notes: list[dict[str, Any]], row: dict[str, Any], **identity: Any) -> str | None:
    reasons = [r for n in notes if _content_matches(n, row) if (r := _note_identity_mismatch(n, **identity)) is not None]
    return "author" if "author" in reasons else ("revision" if reasons else None)


def _build_rows(comments: list[dict[str, Any]], notes: list[dict[str, Any]], **identity: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for comment in comments:
        base = classify_response(comment.get("response"))
        desired = desired_body_for(comment, base)
        sendable = base in SEND
        matches = _matching_notes(notes, {"body": desired, "path": comment["path"], "new_line": comment["new_line"]}, **identity) if sendable else []
        action = "already_published" if sendable and matches else base
        issues = validate_transfer_content(comment, desired, action=action) if action in SEND else []
        response_display = comment.get("response") if comment.get("response") not in (None, "") else "Нет ответа"
        rows.append({
            "comment": comment["id"], "id": comment["id"], "response": response_display,
            "raw_response": comment.get("response"), "action": action, "action_label": ACTION_LABELS[action],
            "body": desired, "path": comment["path"], "new_line": comment["new_line"],
            "existing_note_ids": [n.get("id") for n in matches], "duplicates": max(0, len(matches) - 1),
            "blocked": bool(issues), "issues": issues, "reason": issues[0]["reason"] if issues else None,
            "status": action, "published": False, "confirmed": False, "note_id": None,
            "discussion_id": None, "note_url": None, "author": None,
        })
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


def _freshness_preflight(client: GitLabClient, ident: dict[str, Any], expected_sha: str, comments: list[dict[str, Any]]) -> None:
    host, proj, iid, canonical = ident["host"], ident["project_encoded"], ident["iid"], ident["url"]
    mr_path = f"/projects/{proj}/merge_requests/{iid}"
    mr = client.get(host, mr_path)
    observed_sha = str((mr or {}).get("sha") or "").lower()
    if not observed_sha:
        raise TGitlabError("mr_unavailable", f"MR !{iid} head SHA unavailable", exit_code=EXIT_BLOCKED)
    if observed_sha != expected_sha:
        raise TGitlabError("transfer_review_sha_drift", f"MR head SHA changed before transfer: expected {expected_sha}, observed {observed_sha}",
                           exit_code=EXIT_BLOCKED, details={"expected_sha": expected_sha, "observed_sha": observed_sha},
                           next_actions=[{"kind": "diff", "command": f"t-gitlab diff --url {canonical}", "reason": "Re-read the updated MR diff and line positions", "args": {"url": canonical}}])
    diff_refs = (mr or {}).get("diff_refs") or {}
    diffs_paged = client.paginate(host, f"/projects/{proj}/merge_requests/{iid}/diffs?unidiff=true")
    if not diffs_paged["completeness"]["comprehensive"]:
        raise TGitlabError("transfer_review_diff_incomplete", "Cannot verify line freshness: incomplete diff pagination", exit_code=EXIT_INCOMPLETE, details=diffs_paged["completeness"])
    mr_after = client.get(host, mr_path)
    after_sha = str((mr_after or {}).get("sha") or "").lower()
    after_refs = (mr_after or {}).get("diff_refs") or {}
    if after_sha != observed_sha or after_refs != diff_refs:
        raise TGitlabError("transfer_review_sha_drift", f"MR revision moved while reading diff: expected {observed_sha}, observed {after_sha or observed_sha}",
                           exit_code=EXIT_BLOCKED, details={"expected_sha": expected_sha, "observed_sha": after_sha or observed_sha})
    for comment in comments:
        comment_sha = comment.get("expected_sha")
        if comment_sha and comment_sha != expected_sha:
            raise TGitlabError("transfer_review_sha_drift", f"Comment {comment['id']} was reviewed at {comment_sha}, expected MR head {expected_sha}",
                               exit_code=EXIT_BLOCKED, details={"comment": comment["id"], "expected_sha": expected_sha, "comment_sha": comment_sha})
        try:
            resolve_new_side_position(diffs=diffs_paged["items"], diff_refs=diff_refs, target_path=str(comment["path"]),
                                      new_line=int(comment["new_line"]), mr_url=canonical)
        except TGitlabError as exc:
            raise TGitlabError("transfer_review_line_drift", f"Line freshness check failed for {comment['id']}: {exc.message}", exit_code=EXIT_BLOCKED,
                               details={"comment": comment["id"], "path": comment["path"], "new_line": comment["new_line"], "cause": exc.code}, next_actions=exc.next_actions) from exc
        if comment.get("line_text") is not None:
            want = _norm_path(str(comment["path"]))
            item = next((d for d in diffs_paged["items"] if isinstance(d, dict) and _norm_path(str(d.get("new_path") or d.get("old_path") or "")) == want), None)
            actual = _new_side_line_text(str((item or {}).get("diff") or ""), int(comment["new_line"])) if item else None
            if actual != comment["line_text"]:
                raise TGitlabError("transfer_review_line_drift", f"Line content changed for {comment['id']} at {comment['path']}:{comment['new_line']}", exit_code=EXIT_BLOCKED,
                                   details={"comment": comment["id"], "path": comment["path"], "new_line": comment["new_line"], "expected_line_text": comment["line_text"], "observed_line_text": actual})


def _final_readback_notes(client: GitLabClient, ident: dict[str, Any], expected_sha: str) -> list[dict[str, Any]]:
    mr = client.get(ident["host"], f"/projects/{ident['project_encoded']}/merge_requests/{ident['iid']}")
    observed = str((mr or {}).get("sha") or "").lower()
    if observed != expected_sha:
        raise TGitlabError("transfer_review_sha_drift", f"MR head SHA changed on final readback: expected {expected_sha}, observed {observed or 'unavailable'}", exit_code=EXIT_BLOCKED, details={"expected_sha": expected_sha, "observed_sha": observed})
    return _scan_notes(client, ident)


def _next_action_retry(pr: int, repo: str | None) -> dict[str, Any]:
    args = {"pr": pr, "apply": True}
    command = f"t-gitlab transfer-review --pr {pr} --apply"
    if repo:
        args["repo"] = repo
        command += f" --repo {repo}"
    else:
        command += " --input-file <original-snapshot>"
    return {"kind": "retry", "command": command, "reason": "Retry only missing comments using the same source", "args": args}


def _rejected_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"comment": r["comment"], "action": r["action"], "issues": r["issues"]} for r in rows if r["blocked"]]


def run_transfer_review(client: GitLabClient, params: dict[str, Any], *, plan_only: bool = False,
                        on_prepared: Callable[[dict[str, Any]], None] | None = None) -> tuple[dict[str, Any], int]:
    snapshot = load_review_input(params)
    # load_review_input rejects duplicate IDs before indexing.
    comments_by_id = {comment["id"]: comment for comment in snapshot["comments"]}
    ident = parse_mr_url(snapshot["mr_url"])
    expected_sha = snapshot.get("expected_sha")
    actor = actor_id = None
    identity: dict[str, Any] = {}
    if not plan_only:
        if not expected_sha:
            raise TGitlabError("transfer_expected_sha_missing", "--expected-sha or input snapshot expected_sha is required for --apply", exit_code=EXIT_INVALID)
        actor, actor_id = _current_actor(client, ident["host"])
        identity = {"actor": actor, "actor_id": actor_id, "expected_sha": expected_sha}
    notes = _scan_notes(client, ident)
    rows = _build_rows(snapshot["comments"], notes, **identity)
    table = render_table(rows)
    if plan_only:
        agreed = sum(1 for row in rows if row["action"] in (*SEND, "already_published"))
        already = sum(1 for row in rows if row["action"] == "already_published")
        duplicates = sum(int(row.get("duplicates") or 0) for row in rows)
        ru, en = _counts_ru(agreed, already, already, 0, duplicates), _counts_en(agreed, already, already, 0, duplicates)
        report = format_summary_report(ru)
        return {"schema": SCHEMA_VERSION, "ok": True, "planned": True, "command": "transfer-review", "pr": snapshot["pr"],
                "mr_url": ident["url"], "source": snapshot["source"], "table": table, "rows": rows, "summary": ru,
                "counts": en, "summary_report": report, "report": report, "next_actions": []}, EXIT_OK

    rejected = _rejected_rows(rows)
    if rejected:
        raise TGitlabError("transfer_review_rejected", f"{len(rejected)} approved comment(s) failed mandatory content safety checks",
                           exit_code=EXIT_BLOCKED, details={"rejected": rejected})
    to_check = [comments_by_id[row["comment"]] for row in rows if row["action"] in SEND]
    _freshness_preflight(client, ident, expected_sha, to_check)
    notes = _scan_notes(client, ident)
    rows = _build_rows(snapshot["comments"], notes, **identity)
    rejected_after_rescan = _rejected_rows(rows)
    if rejected_after_rescan:
        raise TGitlabError("transfer_review_rejected", f"{len(rejected_after_rescan)} approved comment(s) failed mandatory content safety checks after rescan",
                           exit_code=EXIT_BLOCKED, details={"rejected": rejected_after_rescan})
    for row in rows:
        row["status"] = ("excluded" if row["action"] == "exclude" else "leave_pending" if row["action"] == "leave_pending"
                         else "already_published" if row["action"] == "already_published" else "pending_retry")
    agreed_rows = [row for row in rows if row["action"] in (*SEND, "already_published")]
    send_rows = [row for row in rows if row["action"] in SEND]
    if send_rows:
        _freshness_preflight(client, ident, expected_sha, [comments_by_id[row["comment"]] for row in send_rows])
    if send_rows and on_prepared is not None:
        on_prepared({"destination": ident["url"], "mr_url": ident["url"],
                     "approved_rows": [{k: row[k] for k in ("comment", "action", "body", "path", "new_line")} for row in agreed_rows],
                     "expected_sha": expected_sha, "actor": actor, "actor_id": actor_id, "baseline_complete": True})
    errors: list[dict[str, Any]] = []
    posted_this_run = 0
    for index, row in enumerate(send_rows):
        try:
            result, code = comment_line(client, mr_url=ident["url"], path=str(row["path"]), new_line=int(row["new_line"]),
                                        expected_sha=expected_sha, body=str(row["body"]), plan_only=False, verbatim=True)
        except TGitlabError as exc:
            row.update(status="pending_retry", error_code=exc.code, error=exc.message)
            errors.append({"comment": row["comment"], "error_code": exc.code, "message": exc.message})
            for later in send_rows[index + 1:]:
                later.update(status="pending_retry", error_code="not_attempted_after_error",
                             error="Earlier comment failed; retry checks GitLab before sending anything")
            break
        result_note_id = result.get("note_id") if isinstance(result, dict) else None
        result_discussion_id = result.get("discussion_id") if isinstance(result, dict) else None
        if (code != EXIT_OK or not isinstance(result, dict) or not result.get("verified")
                or not valid_note_id(result_note_id) or not _known_discussion_id(result_discussion_id)):
            row.update(status="pending_retry", error_code="comment_line_unconfirmed",
                       error="Comment publication was not verified with known note and discussion IDs")
            errors.append({"comment": row["comment"], "error_code": "comment_line_unconfirmed", "message": row["error"]})
            for later in send_rows[index + 1:]:
                later.update(status="pending_retry", error_code="not_attempted_after_error",
                             error="Earlier comment failed; retry checks GitLab before sending anything")
            break
        row.update(
            status="confirmed", published=True, confirmed=True, verified=True, posted_this_run=True,
            note_id=result_note_id, discussion_id=result_discussion_id,
            note_url=result.get("note_url"), author=result.get("author"),
        )
        posted_this_run += 1

    final_notes: list[dict[str, Any]] | None = None
    final_error_code: str | None = None
    try:
        final_notes = _final_readback_notes(client, ident, expected_sha)
    except TGitlabError as exc:
        final_error_code = exc.code
        errors.append({"comment": "*", "error_code": exc.code, "message": exc.message})
    terminal = {"readback_actor_mismatch", "readback_sha_mismatch", "readback_position_mismatch", "readback_body_mismatch"}
    duplicate_count = 0
    for row in agreed_rows:
        if final_notes is None:
            row.update(confirmed=False, published=False, status="pending_retry")
            duplicate_count += int(row.get("duplicates") or 0)
            if not row.get("error_code") and final_error_code:
                row["error_code"], row["error"] = final_error_code, "Final GitLab readback could not verify revision"
            continue
        matches = _matching_notes(final_notes, row, **identity)
        duplicate_count += max(0, len(matches) - 1)
        if row.get("posted_this_run"):
            matches = [note for note in matches
                       if note.get("id") == row.get("note_id") and note.get("discussion_id") == row.get("discussion_id")]
        if row.get("error_code") in terminal:
            row.update(confirmed=False, published=False, status="pending_retry")
        elif matches:
            row.update(confirmed=True, published=True, note_id=row.get("note_id") or matches[0].get("id"),
                       discussion_id=row.get("discussion_id") or matches[0].get("discussion_id"))
            if row["action"] == "already_published":
                row.update(status="already_published", existing_note_ids=[n.get("id") for n in matches])
            else:
                row["status"] = "confirmed"
        else:
            row.update(confirmed=False, published=False, status="pending_retry")
            if not row.get("error_code"):
                reason = _mismatch_reason(final_notes, row, **identity)
                if reason == "author":
                    row["error_code"], row["error"] = "readback_actor_mismatch", f"Final readback author mismatch for comment {row['comment']}"
                elif reason == "revision":
                    row["error_code"], row["error"] = "readback_sha_mismatch", f"Final readback revision mismatch for comment {row['comment']}"
                else:
                    row["error_code"], row["error"] = "readback_missing", "Comment was not observed on final GitLab readback"
                errors.append({"comment": row["comment"], "error_code": row["error_code"], "message": row["error"]})
    confirmed_count = sum(1 for row in agreed_rows if row.get("confirmed"))
    agreed = len(agreed_rows)
    pending = agreed - confirmed_count
    ru, en = _counts_ru(agreed, confirmed_count, confirmed_count, pending, duplicate_count), _counts_en(agreed, confirmed_count, confirmed_count, pending, duplicate_count)
    report, ok = format_summary_report(ru), (final_notes is not None) and (pending == 0)
    payload: dict[str, Any] = {
        "schema": SCHEMA_VERSION, "ok": ok, "partial": not ok, "applied": True, "command": "transfer-review",
        "pr": snapshot["pr"], "mr_url": ident["url"], "expected_sha": expected_sha, "source": snapshot["source"],
        "table": render_table(rows), "rows": rows, "summary": ru, "counts": en, "summary_report": report,
        "report": report, "duplicates": duplicate_count, "posted_this_run": posted_this_run,
        "readback_verified": confirmed_count, "errors": errors,
        "next_actions": build_next_actions([] if ok else [_next_action_retry(snapshot["pr"], params.get("repo"))]),
    }
    if not ok:
        payload["exit_code"] = EXIT_UNKNOWN_MUTATION
        payload["error"] = {"code": "transfer_review_partial", "message": f"{pending} approved comment(s) still need a retry",
                            "hint": "Re-run the same --apply command; GitLab is read first and only missing comments are sent",
                            "details": {"pending_comment_ids": [row["comment"] for row in agreed_rows if not row.get("confirmed")]}}
        return payload, EXIT_UNKNOWN_MUTATION
    return payload, EXIT_OK
