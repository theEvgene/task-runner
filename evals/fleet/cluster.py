#!/usr/bin/env python3
"""Cluster fleet records by kind and assign a triage priority."""
import argparse
import json
import re
from pathlib import Path

FIELDS = frozenset(("session", "kind", "source", "critical", "regression"))
KIND_LABELS = frozenset(("jira-compact", "lan-timeout", "missing-command", "generic"))
SOURCE_LABELS = frozenset(("codex", "t3", "journal", "review", "user"))
FLAG_FIELDS = ("critical", "regression")
SESSION_RE = re.compile(r"[0-9a-f]{64}")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def validate_records(records):
    if not isinstance(records, list):
        raise ValueError("input must be a JSON array")
    validated = []
    seen = set()
    for number, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise ValueError(f"record {number}: expected an object")
        if set(record) != FIELDS:
            raise ValueError(
                f"record {number}: fields must be exactly "
                + ", ".join(sorted(FIELDS)))
        session = record["session"]
        if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
            raise ValueError(
                f"record {number}: session must be 64 lowercase hex characters")
        kind = record["kind"]
        if not isinstance(kind, str) or kind not in KIND_LABELS:
            raise ValueError(
                f"record {number}: kind must be one of "
                + ", ".join(sorted(KIND_LABELS)))
        source = record["source"]
        if not isinstance(source, str) or source not in SOURCE_LABELS:
            raise ValueError(
                f"record {number}: source must be one of "
                + ", ".join(sorted(SOURCE_LABELS)))
        for field in FLAG_FIELDS:
            if type(record[field]) is not bool:
                raise ValueError(f"record {number}: {field} must be a boolean")
        key = (session, kind, source, record["critical"], record["regression"])
        if key not in seen:
            seen.add(key)
            validated.append(record)
    return validated


def cluster(records):
    groups = {}
    for record in validate_records(records):
        group = groups.setdefault(record["kind"], {"sessions": set(), "urgent": False})
        group["sessions"].add(record["session"])
        if record["critical"] or record["regression"]:
            group["urgent"] = True
    result = []
    for kind in sorted(groups):
        group = groups[kind]
        sessions = len(group["sessions"])
        if group["urgent"]:
            priority = "urgent"
        elif sessions >= 3:
            priority = "required"
        elif sessions == 2:
            priority = "candidate"
        else:
            priority = "observe"
        result.append({"kind": kind, "sessions": sessions, "priority": priority})
    return result


def load_records(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(text, object_pairs_hook=_unique_object)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Cluster fleet records by kind and assign observe/candidate/required/urgent priority.")
    parser.add_argument("file", type=Path, metavar="FILE", help="JSON array of fleet records")
    args = parser.parse_args(argv)
    try:
        records = load_records(args.file)
        result = cluster(records)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
