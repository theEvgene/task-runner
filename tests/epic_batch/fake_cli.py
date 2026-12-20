"""Offline fake t-jira/t-gitlab CLI for epic_batch fixture tests."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def _opt(args: list[str], name: str) -> str | None:
    try:
        index = args.index(name)
    except ValueError:
        return None
    return args[index + 1] if index + 1 < len(args) else None


def _lookup(fixture: dict, tool: str, key: str) -> dict:
    table = fixture.get(tool) or {}
    entry = table.get(key)
    if entry is None and tool == "gitlab":
        entry = (table.get("default") or {}).get(key)
    if entry is None:
        return {
            "exit": 1,
            "stdout": {
                "ok": False,
                "error": {"code": "fixture_missing", "message": f"no fixture for {tool}:{key}"},
            },
        }
    return entry


def main() -> int:
    tool = sys.argv[1]
    fixture_path = Path(sys.argv[2])
    args = sys.argv[3:]
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    log_path = fixture.get("call_log")
    if isinstance(log_path, str):
        with Path(log_path).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool, "args": args}) + "\n")

    action = args[0] if args else ""
    if tool == "jira":
        if action == "read-fields":
            key = f"read-fields:{_opt(args, '--issue')}"
        elif action == "extract":
            key = f"extract:{_opt(args, '--issue')}"
        elif action == "read-chunk":
            key = f"read-chunk:{_opt(args, '--id')}:{_opt(args, '--offset')}"
            stored = (fixture.get("jira") or {}).get("stored")
            if key not in (fixture.get("jira") or {}) and isinstance(stored, dict):
                cid = _opt(args, "--id")
                raw = stored.get(cid)
                if isinstance(raw, str):
                    offset = int(_opt(args, "--offset") or "0")
                    chunk = raw[offset : offset + 120]
                    nxt = offset + len(chunk)
                    payload = {
                        "ok": True,
                        "id": cid,
                        "offset": offset,
                        "text": chunk,
                        "next_offset": nxt if nxt < len(raw) else None,
                    }
                    print(json.dumps(payload))
                    return 0
        else:
            key = action
    else:
        if action == "diff":
            key = f"diff:{_opt(args, '--url')}"
        elif action == "read-chunk":
            key = f"read-chunk:{_opt(args, '--handle')}:{_opt(args, '--chunk')}"
        else:
            key = action

    entry = _lookup(fixture, tool, key)
    sleep_for = entry.get("sleep")
    if isinstance(sleep_for, (int, float)) and sleep_for > 0:
        time.sleep(float(sleep_for))
    if "stdout" in entry:
        print(json.dumps(entry["stdout"], ensure_ascii=True))
    if "stderr" in entry:
        sys.stderr.write(str(entry["stderr"]))
    return int(entry.get("exit", 0))


if __name__ == "__main__":
    raise SystemExit(main())
