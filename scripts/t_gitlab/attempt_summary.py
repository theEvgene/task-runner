"""Conservative Playwright list-reporter attempt evidence."""
import re
from collections import Counter
from pathlib import Path

from .chunks import operation_chunk_handle, write_chunks

TOTAL = re.compile(r'^\s*(\d+) (failed|passed|flaky|interrupted|skipped|did not run)(?:\s+\([^)]*\))?\s*$')
IDENTITY = re.compile(r'\[(.+?)\]\s*(?:›|â€º)\s*(.+)$')
RESULT_RETRY = re.compile(r'\s+\(retry #(\d+)\)$', re.I)
DETAIL_RETRY = re.compile(r'\s*Retry #(\d+)(?:\s+[-─━]+)?\s*', re.I)
RESULT = re.compile(r'^\s*(ok|x|[-✓✘✔×])\s*\d+\s+')
RESULT_DURATION = re.compile(r'\s*\([\d.]+(?:ms|s|m|h)\)\s*$', re.I)
HEADING = re.compile(r'^\s*\d+\)\s+')
UNNAMED = re.compile(r'([^\r\n]+?:\d+(?::\d+)?\s+(?:›|â€º)\s+.+)$')
RUN_SIZE = re.compile(r'^Running (\d+) tests? using \d+ workers?$')


def _complete_history(test: dict) -> bool:
    attempts = test["attempts"]
    if not attempts or any(entry["attempt"] != i for i, entry in enumerate(attempts)):
        return False
    if test["outcome"] == "passed":
        return (attempts[-1]["status"] == "passed" and all(a["status"] in ("passed", "skipped") for a in attempts)
                and all(n < len(attempts) for n in test["retries_seen"]))
    expected = "failed" if test["outcome"] == "all_failed" else "passed"
    expected_outcome = ("passed_on_retry" if len(attempts) > 1 else "passed") if expected == "passed" else "all_failed"
    return (test["outcome"] == expected_outcome and attempts[-1]["status"] == expected
            and all(entry["status"] == "failed" for entry in attempts[:-1])
            and all(retry < len(attempts) for retry in test["retries_seen"]))


def _named_footer_tests(lines: list[str]) -> tuple[dict[str, str], dict[str, str], bool, Counter]:
    """Footer entries preserve literal titles without reporter retry decorations."""
    titles = {}
    outcomes = {}
    result_rows = Counter()
    listing = False
    expected = {}
    for line in lines:
        result = RESULT.match(line)
        if result:
            entry = RESULT_DURATION.sub('', line[result.end():]).strip()
            result_rows[entry] += 1
        total = TOTAL.match(line)
        if total:
            category = total.group(2)
            expected[category] = int(total.group(1))
            listing = category in ("failed", "flaky", "interrupted")
        elif listing and line.startswith("    ") and (IDENTITY.fullmatch(line.strip()) or UNNAMED.fullmatch(line.strip())):
            entry = line.strip()
            titles[entry] = entry if entry in result_rows else re.sub(r'\s+─+$', '', entry)
            outcomes[titles[entry]] = category
        else:
            listing = False
    named_count = sum(expected.get(category, 0) for category in ("failed", "flaky", "interrupted"))
    return titles, outcomes, bool(expected) and len(outcomes) == named_count, result_rows


def _recover_serial_reruns(tests, test_count):
    """A serial group can rerun passing or previously skipped members."""
    surplus = len(tests) - test_count
    for t in tests.values():
        surplus += max(0, sum(a["attempt"] == 0 for a in t["attempts"]) - 1)
    if surplus <= 0:
        return
    candidates = []
    for (project, title), test in tests.items():
        suffix = RESULT_RETRY.search(title)
        if not suffix or test["outcome"] not in ("passed", "skipped") or not test["attempts"]:
            continue
        if not all(a == {"attempt": 0, "status": test["outcome"]} for a in test["attempts"]):
            continue
        parent = (project, title[:suffix.start()])
        if parent in tests and tests[parent]["outcome"] in ("passed", "skipped"):
            candidates.append(((project, title), parent, int(suffix.group(1))))
    # Collapse only when the complete reporter totals force every such row
    # to be a rerun. Otherwise an identically spelled literal title is possible.
    if len(candidates) != surplus:
        return
    for key, parent, attempt in sorted(candidates, key=lambda row: row[2]):
        base = tests.get(parent)
        if base is None or attempt != len(base["attempts"]):
            continue
        status = tests[key]["outcome"]
        base["attempts"].append({"attempt": attempt, "status": status})
        if status == "passed":
            base["outcome"] = "passed"
        if attempt not in base["retries_seen"]:
            base["retries_seen"].append(attempt)
        tests[key]["attempts"].pop()
        if not tests[key]["attempts"]:
            del tests[key]


def parse_attempt_summary(trace: str) -> dict:
    tests, totals = {}, {}
    details = set()
    conflicting_totals = False
    current = None
    group = None
    lines = trace.splitlines()
    footer_rows, footer_tests, names_complete, remaining = _named_footer_tests(lines)
    for line in lines:
        match = TOTAL.match(line)
        if match:
            group, current = match.group(2), None
            count = int(match.group(1))
            if group in totals and totals[group] != count:
                conflicting_totals = True
            totals[group] = count
            continue
        heading = HEADING.match(line) if line.startswith('  ') else None
        is_result = RESULT.match(line)
        row = is_result or heading
        content = line[row.end():] if row else line.strip()
        if not row and group in ("failed", "flaky", "interrupted"):
            content = footer_rows.get(content, content)
        if heading and content not in footer_tests:
            content = re.sub(r'\s+[─-]{2,}\s*$', '', content)
        if is_result:
            content = RESULT_DURATION.sub('', content)
            remaining[content] -= 1
        identity = None
        if row or (group in ("failed", "flaky", "interrupted") and content in footer_tests):
            identity = IDENTITY.fullmatch(content) or UNNAMED.fullmatch(content)
        if identity:
            project, title = identity.groups() if identity.re is IDENTITY else ("", identity.group(1))
            if heading and names_complete and content not in footer_tests and (project, title) not in tests:
                current = None
                continue
            retry = RESULT_RETRY.search(title) if is_result else None
            if retry and names_complete:
                plain_title = title[:retry.start()]
                plain_row = content.removesuffix(title) + plain_title
                # A successful retry is listed as flaky, even when a separate
                # passing test has a literal retry suffix at the same location.
                outcome = footer_tests.get(plain_row)
                history = tests.get((project, plain_title), {}).get("attempts", [])
                number = int(retry.group(1))
                occupied = any(a["attempt"] == number or a["status"] == "passed" for a in history)
                previous_failed = any(a["attempt"] == number - 1 and a["status"] == "failed" for a in history)
                exact_attempts = tests.get((project, title), {}).get("attempts", [])
                needs_initial = content in footer_tests and not any(a["attempt"] == 0 for a in exact_attempts)
                if (occupied or outcome is None or (needs_initial and not remaining[content])
                        or (not previous_failed and (needs_initial or remaining[plain_row]))
                        or (is_result.group(1) in ('ok', '✓', '✔') and outcome != 'flaky')):
                    retry = None
            elif retry and content in footer_tests:
                retry = None
            title = (title[:retry.start()] if retry else title).strip()
            if '›' not in title and 'â€º' not in title:
                current = None
                continue
            key = (project, title)
            item = tests.setdefault(key, {"project": project, "title": title, "retries_seen": [], "attempts": [], "outcome": "unknown"})
            current = key
            if re.match(r'^\s*\d+\)', line):
                details.add(key)
            if is_result:
                number = int(retry.group(1)) if retry else 0
                mark = is_result.group(1)
                status = 'skipped' if mark == '-' else 'passed' if mark in ('ok', '✓', '✔') else 'failed'
                item['attempts'].append({"attempt": number, "status": status})
                if number and number not in item['retries_seen']:
                    item['retries_seen'].append(number)
                if status == 'skipped':
                    item['outcome'] = 'skipped'
                elif status == 'passed':
                    item['outcome'] = 'passed_on_retry' if number else 'passed'
            elif group in ('failed', 'flaky') and (item['attempts'] or key in details) and not re.match(r'^\s*\d+\)', line):
                outcome = 'all_failed' if group == 'failed' else 'passed_on_retry'
                if item['outcome'] not in ('unknown', outcome):
                    outcome = 'unknown'
                item['outcome'] = outcome
            elif group == "interrupted":
                item["outcome"] = "interrupted"
            else:
                group = None
            continue
        retry = DETAIL_RETRY.fullmatch(line)
        if retry and current is not None and current in details:
            number = int(retry.group(1))
            if number not in tests[current]['retries_seen']:
                tests[current]['retries_seen'].append(number)
    run_sizes = [int(m[1]) for line in lines if (m := RUN_SIZE.fullmatch(line.strip()))]
    if names_complete and not conflicting_totals and run_sizes == [sum(totals.values())]:
        _recover_serial_reruns(tests, run_sizes[0])
    complete = (bool(totals and tests) and not conflicting_totals
                and (not run_sizes or run_sizes == [len(tests)])
                and all(_complete_history(t) for t in tests.values()))
    for category, outcome in [('failed', 'all_failed'), ('flaky', 'passed_on_retry'), ('passed', 'passed')]:
        if sum(t['outcome'] == outcome for t in tests.values()) != totals.get(category, 0):
            complete = False
    if any(totals.get(category) for category in ("skipped", "did not run", "interrupted")):
        complete = False
    return {"totals": totals, "tests": list(tests.values()), "evidence": "observed" if complete else "incomplete"}


def store_job_trace(trace: str, chunk_dir: str | Path | None, key: str, job_id: int, sha: str, name: str | None) -> dict:
    return write_chunks(
        kind="job-log", payload=trace, chunk_dir=chunk_dir, handle=operation_chunk_handle("trace", key),
        metadata={"job_id": job_id, "sha": sha, "job_name": name},
    )


def store_attempt_summary(trace: str, chunk_dir: str | Path | None, handle_key: str, job_id: int, sha: str) -> dict:
    summary = parse_attempt_summary(trace)
    tests = summary.pop("tests")
    chunks = write_chunks(
        kind="attempt-summary", payload=tests, chunk_dir=chunk_dir,
        handle=operation_chunk_handle("attempt", handle_key), metadata={"job_id": job_id, "sha": sha},
    )
    return {**summary, "tests": [], "omitted_count": len(tests), "chunks": chunks}
