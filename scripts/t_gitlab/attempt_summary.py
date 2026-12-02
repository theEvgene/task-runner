"""Conservative Playwright list-reporter attempt evidence."""
import hashlib
import re

TOTAL = re.compile(r'^\s*(\d+) (failed|passed|flaky|skipped|did not run)(?:\s+\([^)]*\))?\s*$')
IDENTITY = re.compile(r'\[([^]]+)\]\s*(?:›|â€º)\s*(.+?)(?:\s+[─-]{2,}\s*)?$')
RETRY = re.compile(r'Retry #(\d+)', re.I)
RESULT = re.compile(r'^\s*[✓✘✔×]\s*\d+\s+')


def parse_attempt_summary(trace: str) -> dict:
    tests, totals = {}, {}
    details = set()
    current = None
    group = None
    for line in trace.splitlines():
        match = TOTAL.match(line)
        if match:
            totals[match.group(2)] = int(match.group(1))
            group, current = match.group(2), None
            continue
        retry = RETRY.search(line)
        identity = IDENTITY.search(line)
        if identity:
            project, title = identity.groups()
            title = re.sub(r'\s*\([\d.]+(?:ms|s|m|h)\)\s*$', '', title, flags=re.I)
            title = re.sub(r'\s*\(retry #\d+\)\s*$', '', title, flags=re.I).strip()
            if '›' not in title and 'â€º' not in title:
                current = None
                continue
            key = (project, title)
            item = tests.setdefault(key, {"project": project, "title": title, "retries_seen": [], "attempts": [], "outcome": "unknown"})
            current = key
            if re.match(r'^\s*\d+\)', line):
                details.add(key)
            if RESULT.match(line):
                number = int(retry.group(1)) if retry else 0
                status = 'passed' if line.lstrip().startswith(('✓', '✔')) else 'failed'
                item['attempts'].append({"attempt": number, "status": status})
                if number and number not in item['retries_seen']:
                    item['retries_seen'].append(number)
                if status == 'passed':
                    item['outcome'] = 'passed_on_retry' if number else 'passed'
            elif group in ('failed', 'flaky') and (item['attempts'] or key in details) and not re.match(r'^\s*\d+\)', line):
                item['outcome'] = 'all_failed' if group == 'failed' else 'passed_on_retry'
            else:
                group = None
            continue
        if retry and current is not None:
            number = int(retry.group(1))
            if number not in tests[current]['retries_seen']:
                tests[current]['retries_seen'].append(number)
    complete = bool(totals and tests) and all(t['outcome'] != 'unknown' for t in tests.values())
    for category, outcome in [('failed', 'all_failed'), ('flaky', 'passed_on_retry'), ('passed', 'passed')]:
        if sum(t['outcome'] == outcome for t in tests.values()) != totals.get(category, 0):
            complete = False
    if totals.get('skipped', 0) or totals.get('did not run', 0):
        complete = False
    return {"totals": totals, "tests": list(tests.values()), "evidence": "observed" if complete else "incomplete"}


def attempt_handle(value: str) -> str:
    return "attempt-" + hashlib.sha256(value.encode()).hexdigest()[:56]
