"""Conservative Playwright failure/attempt evidence; no filename-only inference."""
from __future__ import annotations

import json
import re
from collections import defaultdict

from .artifact_archive import MAX_REPORT, archive_match, archive_name_match
from .attempt_summary import DETAIL_RETRY, HEADING, IDENTITY, UNNAMED

VISUAL = re.compile(r"toHaveScreenshot|toMatchSnapshot", re.I)
DIFFERENCE = re.compile(r"pixels?(?: \([^\n]*?\))? (?:are|is) different|pixel difference|different pixels|image(?:s)? (?:are|is) different|snapshot mismatch", re.I)
TIMEOUT = re.compile(r"TimeoutError|timed out|timeout[^\n]*exceeded|exceeded[^\n]*timeout", re.I)
PATH_LINE = re.compile(r"^\s*(Expected|Received|Actual|Diff|Snapshot|Expected snapshot):\s*(.+?\.png)\s*$", re.I | re.M)
ROLE_SUFFIX = re.compile(r"-(actual|expected|diff)(?:\.png)?$", re.I)


def is_visual_mismatch(message):
    return bool(VISUAL.search(message) and DIFFERENCE.search(message) and not TIMEOUT.search(message))


def snapshot_hint(message):
    paths = {m.group(2).strip() for m in PATH_LINE.finditer(message)
             if m.group(1).lower() in ("snapshot", "expected snapshot")}
    return next(iter(paths)) if len(paths) == 1 else None


def _trace_attempts(trace):
    """Use explicit Playwright detail headings and retry boundaries only."""
    identity = None
    retry = 0
    lines = []
    def flush():
        if identity and lines:
            return {"test_id": identity, "attempt": retry, "message": "\n".join(lines)}
        return None
    for line in trace.splitlines():
        heading = HEADING.match(line)
        marker = DETAIL_RETRY.fullmatch(line)
        if heading:
            content = line[heading.end():].strip()
            content = re.sub(r"\s+[─-]{2,}\s*$", "", content)
            if IDENTITY.fullmatch(content) or UNNAMED.fullmatch(content):
                entry = flush()
                if entry:
                    yield entry
                identity, retry, lines = content, 0, []
                continue
        if marker and identity:
            entry = flush()
            if entry:
                yield entry
            retry, lines = int(marker.group(1)), []
        elif identity:
            lines.append(line)
    entry = flush()
    if entry:
        yield entry


def trace_rows(trace):
    for attempt in _trace_attempts(trace):
        message = attempt.pop("message")
        # A mixed functional assertion or timeout is not a baseline candidate.
        errors = re.findall(r"^\s*(?:Error|AssertionError|TimeoutError):[^\n]*", message, re.M)
        if not is_visual_mismatch(message) or len(errors) != 1 or not VISUAL.search(errors[0]):
            continue
        roles = defaultdict(set)
        for match in PATH_LINE.finditer(message):
            kind, path = match.group(1).lower(), match.group(2)
            role = {"received": "actual", "actual": "actual", "expected": "expected", "diff": "diff"}.get(kind)
            if role:
                roles[role].add(path)
        # Multiple screenshots in one attempt need reporter-level attachment identity.
        yield {**attempt, "roles": {k: list(v) for k, v in roles.items()},
               "snapshot_hint": snapshot_hint(message), "source": "trace"}


def _items(value):
    return value if isinstance(value, list) else []


def repo_relative(path, root_dir):
    """Derive an explicit repo-relative path from a reporter absolute path.

    Only a path below the report's own `config.rootDir` is accepted; content
    identity is still proven separately against the pinned SHA.
    """
    if not isinstance(path, str) or not isinstance(root_dir, str):
        return None
    normalized = path.replace("\\", "/")
    root = root_dir.replace("\\", "/").rstrip("/")
    if not root or not normalized.startswith(root + "/"):
        return None
    relative = normalized[len(root) + 1:]
    parts = relative.split("/")
    if (not relative.lower().endswith(".png") or len(relative) > 1024
            or any(p in ("", ".", "..") or re.search(r'[\x00-\x1f<>:"|?*]', p) for p in parts)):
        return None
    return relative


def _attachment_entries(result):
    rows = defaultdict(list)
    for attachment in _items(result.get("attachments")):
        if not isinstance(attachment, dict):
            continue
        name = attachment.get("name") or ""
        if not isinstance(name, str):
            continue
        role = ROLE_SUFFIX.search(name)
        if role and isinstance(attachment.get("path"), str):
            rows[role.group(1).lower()].append({"name": name, "path": attachment["path"]})
    return rows


def reporter_rows(archive):
    """Read only JSON reports with the Playwright suites/specs/tests/results shape."""
    for info in archive.infolist():
        if info.is_dir() or not info.filename.lower().endswith(".json") or info.file_size > MAX_REPORT:
            continue
        try:
            report = json.loads(archive.read(info))
        except (ValueError, UnicodeError):
            continue
        if not isinstance(report, dict) or not isinstance(report.get("suites"), list) or not isinstance(report.get("stats"), dict):
            continue
        config = report.get("config")
        root_dir = config.get("rootDir") if isinstance(config, dict) else None
        stack = list(report["suites"])
        while stack:
            suite = stack.pop()
            if not isinstance(suite, dict):
                continue
            stack.extend(_items(suite.get("suites")))
            for spec in _items(suite.get("specs")):
                if not isinstance(spec, dict) or not isinstance(spec.get("id"), str):
                    continue
                for test in _items(spec.get("tests")):
                    if not isinstance(test, dict):
                        continue
                    project = test.get("projectId") or test.get("projectName")
                    if not isinstance(project, str):
                        continue
                    identity = f"{spec['id']}:{project}"
                    for result in _items(test.get("results")):
                        if not isinstance(result, dict) or type(result.get("retry")) is not int or result["retry"] < 0:
                            continue
                        if result.get("status") != "failed":
                            continue
                        errors = result.get("errors") or ([result["error"]] if result.get("error") else [])
                        if not isinstance(errors, list) or len(errors) != 1 or not isinstance(errors[0], dict):
                            continue
                        message = errors[0].get("message") or ""
                        if not isinstance(message, str) or not is_visual_mismatch(message):
                            continue
                        roles = _attachment_entries(result)
                        expected = roles.get("expected") or []
                        # Prefer the explicitly reported repository snapshot path
                        # over the display-only `Snapshot:` message name.
                        hint = repo_relative(expected[0]["path"], root_dir) if len(expected) == 1 else None
                        yield {"test_id": identity, "test_file": spec.get("file"),
                               "attempt": result["retry"], "roles": dict(roles),
                               "snapshot_hint": hint or snapshot_hint(message), "source": "json_reporter"}


def matched_rows(archive, trace):
    """Prefer reporter evidence where present; do not merge guessed identities."""
    names = {i.filename for i in archive.infolist() if not i.is_dir()}
    rows = list(reporter_rows(archive))
    if not rows:
        rows = list(trace_rows(trace))
    counts = defaultdict(int)
    for row in rows:
        counts[row["test_id"], row["attempt"]] += 1
    for row in rows:
        roles = row.pop("roles")
        matched = {}
        for role in ("actual", "expected", "diff"):
            values = roles.get(role) or []
            if len(values) == 1:
                entry = values[0]
                if isinstance(entry, dict):
                    path = (archive_match(entry.get("path"), names)
                            or archive_name_match(entry.get("name"), names))
                else:
                    path = archive_match(entry, names)
                if path and path.lower().endswith(".png"):
                    matched[role] = path
        reason = None
        if counts[row["test_id"], row["attempt"]] != 1:
            reason = "duplicate_test_attempt_evidence"
        elif len(matched) != 3 or len(set(matched.values())) != 3:
            reason = "artifact_pair_unproven"
        yield {**row, "paths": matched, "reason": reason}
