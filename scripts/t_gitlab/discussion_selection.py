"""Fetch discussions and verify targeted selection evidence."""

def positive_id(value):
    return type(value) is int and value > 0


def fetch_discussions(client, host, path, discussion_id, note_id):
    if discussion_id:
        raw = client.get(host, f"{path}/{discussion_id}")
        valid = (isinstance(raw, dict) and raw.get("id") == discussion_id
                 and isinstance(raw.get("notes"), list) and bool(raw["notes"]))
        completeness = {"comprehensive": valid, "truncated": False,
                        "server_limits_hit": False, "reasons": [] if valid else ["malformed_discussion"]}
        return ([raw] if valid else []), completeness
    paged = client.paginate(host, path)
    items, completeness = paged["items"], paged["completeness"]
    if note_id is not None:
        # Older persisted requests may contain either a decimal string or an integer.
        selector = str(note_id)
        items = [d for d in items if isinstance(d, dict) and isinstance(d.get("notes"), list) and any(
            isinstance(n, dict) and positive_id(n.get("id")) and str(n["id"]) == selector for n in d["notes"])]
        if any(not isinstance(d.get("id"), str) or not d["id"].strip() for d in items):
            completeness = {**completeness, "comprehensive": False,
                            "reasons": [*completeness.get("reasons", []), "missing_discussion_identity"]}
            items = [d for d in items if isinstance(d.get("id"), str) and d["id"].strip()]
    return items, completeness
