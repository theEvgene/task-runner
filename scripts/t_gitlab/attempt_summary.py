"""Conservative Playwright list-reporter attempt evidence from sanitized traces."""
import re

HEADING = re.compile(r'^\s*\d+\)\s+\[(?:desktop|mobile)\]\s*(?:›|â€º)\s*(.+?)\s*$')
RETRY = re.compile(r'^\s*Retry #(\d+)')
TOTAL = re.compile(r'^\s*(\d+) (failed|passed|flaky|skipped|did not run)(?:\s+\([^)]*\))?\s*$')
SUMMARY = re.compile(r'^\s*\[(?:desktop|mobile)\]\s*(?:›|â€º)\s*(.+?)\s*$')


def parse_attempt_summary(trace: str) -> dict:
    tests = {}
    totals = {}
    current = None
    group = None
    for line in trace.splitlines():
        match = TOTAL.match(line)
        if match:
            totals[match.group(2)] = int(match.group(1))
            group = match.group(2)
            current = None
            continue
        match = HEADING.match(line)
        if match:
            current = match.group(1)
            tests.setdefault(current, {"title": current, "retries_seen": [], "outcome": "unknown"})
            group = None
            continue
        match = RETRY.match(line)
        if match and current is not None:
            tests[current]["retries_seen"].append(int(match.group(1)))
            continue
        match = SUMMARY.match(line)
        if match and group in ("failed", "flaky"):
            title = match.group(1)
            item = tests.setdefault(title, {"title": title, "retries_seen": [], "outcome": "unknown"})
            item["outcome"] = "all_failed" if group == "failed" else "passed_on_retry"
    return {"totals": totals, "tests": list(tests.values()), "evidence": "incomplete" if not totals or any(t["outcome"] == "unknown" for t in tests.values()) else "observed"}
