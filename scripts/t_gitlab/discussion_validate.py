"""Validate selectors for discussion reads."""

import re
from urllib.parse import urlsplit

from .models import EXIT_INVALID, TGitlabError, parse_mr_url


def discussion_params(args):
    raw_url = args.url or ""
    url = parse_mr_url(raw_url)["url"]
    fragment = urlsplit(raw_url).fragment
    match = re.fullmatch(r"note_([1-9][0-9]{0,18})", fragment) if fragment else None
    if fragment and not match:
        raise TGitlabError("invalid_note_id", "Invalid MR note fragment", exit_code=EXIT_INVALID)
    note_id = (args.note_id or "").strip()
    if note_id and not re.fullmatch(r"[1-9][0-9]{0,18}", note_id):
        raise TGitlabError("invalid_note_id", "Invalid --note-id", exit_code=EXIT_INVALID)
    if match and note_id and match.group(1) != note_id:
        raise TGitlabError("selector_conflict", "Note selectors disagree", exit_code=EXIT_INVALID)
    disc = (args.discussion_id or "").strip()
    if disc and not re.fullmatch(r"[A-Za-z0-9_-]+", disc):
        raise TGitlabError("invalid_discussion_id", "Invalid --discussion-id", exit_code=EXIT_INVALID)
    note_id = note_id or (match.group(1) if match else None)
    if disc and note_id:
        raise TGitlabError("selector_conflict", "Choose one discussion selector", exit_code=EXIT_INVALID)
    result = {
        "url": url,
        "unresolved": bool(args.unresolved),
        "include_system": bool(args.include_system),
        "include_non_resolvable": bool(args.include_non_resolvable),
    }
    if disc:
        result["discussion_id"] = disc
    if note_id:
        result["note_id"] = note_id
    return result
