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
        selector = int(note_id) if type(note_id) is int or (isinstance(note_id, str) and note_id.isdecimal()) else None
        items = [d for d in items if isinstance(d, dict) and isinstance(d.get("notes"), list) and any(
            isinstance(n, dict) and positive_id(n.get("id")) and n["id"] == selector for n in d["notes"])]
    return items, completeness
