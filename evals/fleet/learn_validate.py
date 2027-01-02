from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from learn_saved import confirmed_answers_valid, valid_answer

CANDIDATE_MANIFEST_SCHEMA = "fleet-replay-bundles/1"
REGRADE_SCHEMA = "fleet-candidate-regrade/1"
EVIDENCE_SCHEMA = "fleet-candidate-evidence/1"
PROVENANCE_SCHEMA = "fleet-candidate-provenance/1"
FIELDS = ("session", "kind", "source", "critical", "regression")
EVENT_FIELDS = frozenset(FIELDS)
KINDS = frozenset(("jira-compact", "lan-timeout", "missing-command", "generic"))
SOURCES = frozenset(("codex", "t3", "journal", "review", "user"))
PRIORITIES = ("observe", "candidate", "required", "urgent")
KIND_CASES = {
    "jira-compact": ("argv/fields", "holdout/read"),
    "lan-timeout": ("argv/file", "holdout/files"),
}
CASE_FIELDS = ("key", "suite", "id", "source", "request")
PROV_ROW_FIELDS = ("key", "suite", "id", "source", "fixture", "fixture_digest")
BUNDLE_FILES = ("provenance.json", "cases.json", "expected.json", "tools.json")
STATUSES = frozenset((
    "pass", "wrong", "operation", "arguments", "format",
    "incomplete", "unexpected_tool",
))
ARM_REASONS = frozenset((
    "missing-row", "duplicate-row", "unknown-status", "incomplete-status",
    "incomplete-answer", "incomplete-grade", "status-mismatch",
))
BLOCK_REASONS = frozenset((
    "unknown-kind", "canonical-unavailable", "cluster-kind-mismatch",
    "cluster-mismatch", "provenance-mismatch", "cases-mismatch",
    "expected-mismatch", "tools-mismatch", "context-mismatch",
    "evidence-invalid", "evidence-cases-mismatch", "evidence-context-mismatch",
    "manifest-entry-invalid", "manifest-path-mismatch", "manifest-cases-mismatch",
    "invalid-bundle",
))
ARM_REQ = frozenset(("saved_status", "regraded", "answer", "verdict", "reason"))
ARM_KEYS = ARM_REQ | frozenset(("unexpected_flags", "missing_flags"))
CASE_REASONS = BLOCK_REASONS | frozenset((
    "before-not-wrong", "after-not-pass", "unknown-kind", "answer-not-argv",
    "wrong-command", "specific-flag-miss-absent", "specific-flag-still-present",
)) | frozenset(
    f"{arm}-{reason}" for arm in ("before", "after") for reason in ARM_REASONS)
ARM_ALLOWED = ARM_REASONS | BLOCK_REASONS
CASE_KEYS = frozenset(("key", "suite", "id", "expected", "before", "after",
                       "verdict", "reason"))
RESULT_REQ = frozenset(("schema", "bundle", "bundle_digest", "verdict", "cases"))
SESSION_RE = re.compile(r"[0-9a-f]{64}")
HEX64 = re.compile(r"[0-9a-f]{64}")


class StageError(Exception):
    """A named stage failure without untrusted diagnostics."""

    def __init__(self, stage, reason):
        super().__init__(reason)
        self.stage = stage
        self.reason = reason


def _one(value, allowed):
    return isinstance(value, str) and value in allowed


def _str(value):
    return isinstance(value, str) and bool(value)


def _hex(value):
    return isinstance(value, str) and HEX64.fullmatch(value) is not None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _fail(stage, reason="invalid output"):
    raise StageError(stage, reason)


def _exact(value, keys, stage):
    if not isinstance(value, dict) or set(value) != set(keys):
        _fail(stage)
    return value


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError("non-finite JSON number")


def parse_json(text, stage):
    if not isinstance(text, str):
        _fail(stage, "invalid JSON")
    try:
        return json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, TypeError, RecursionError):
        _fail(stage, "invalid JSON")


def validate_events(value, stage):
    if not isinstance(value, list):
        _fail(stage, "invalid event records")
    result = []
    for record in value:
        if not isinstance(record, dict) or set(record) != EVENT_FIELDS:
            _fail(stage, "invalid event records")
        session = record["session"]
        if not _str(session) or SESSION_RE.fullmatch(session) is None:
            _fail(stage, "invalid event records")
        if (not _one(record["kind"], KINDS)
                or not _one(record["source"], SOURCES)
                or type(record["critical"]) is not bool
                or type(record["regression"]) is not bool):
            _fail(stage, "invalid event records")
        result.append({field: record[field] for field in FIELDS})
    return result


def validate_clusters(value):
    if not isinstance(value, list):
        _fail("cluster", "invalid clusters")
    result = []
    seen = set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {"kind", "sessions", "priority"}:
            _fail("cluster", "invalid clusters")
        kind = row["kind"]
        sessions = row["sessions"]
        priority = row["priority"]
        if (not _one(kind, KINDS)
                or type(sessions) is not int or sessions < 1
                or not _one(priority, PRIORITIES) or kind in seen):
            _fail("cluster", "invalid clusters")
        seen.add(kind)
        result.append({"kind": kind, "sessions": sessions, "priority": priority})
    return result


def _selection(clusters):
    selected = []
    skipped = []
    unmapped = []
    for cluster in clusters:
        if cluster["priority"] == "observe":
            skipped.append({**cluster, "reason": "observe"})
        elif cluster["kind"] not in KIND_CASES:
            skipped.append({**cluster, "reason": "unmapped-kind"})
            unmapped.append(cluster["kind"])
        else:
            selected.append(cluster)
    return selected, skipped, unmapped


def _validate_skipped(value, stage):
    if not isinstance(value, list):
        _fail(stage)
    for row in value:
        if (not isinstance(row, dict)
                or set(row) != {"kind", "sessions", "priority", "reason"}):
            _fail(stage)
        if (not _one(row["kind"], KINDS)
                or type(row["sessions"]) is not int or row["sessions"] < 1
                or not _one(row["priority"], PRIORITIES)
                or not _one(row["reason"], ("observe", "unmapped-kind"))):
            _fail(stage)
    return value


def validate_manifest(value, clusters):
    _exact(value, ("schema", "clusters", "clusters_digest", "bundles", "skipped"),
           "generate")
    if value["schema"] != CANDIDATE_MANIFEST_SCHEMA:
        _fail("generate")
    try:
        raw_clusters = validate_clusters(value["clusters"])
    except StageError:
        _fail("generate")
    if (raw_clusters != clusters
            or value["clusters_digest"] != _digest(clusters)):
        _fail("generate")
    selected, skipped, _ = _selection(clusters)
    if (not isinstance(value["bundles"], dict)
            or _validate_skipped(value["skipped"], "generate") != skipped):
        _fail("generate")
    entries = value["bundles"]
    if set(entries) != {cluster["kind"] for cluster in selected}:
        _fail("generate")
    bundles = {}
    for cluster in selected:
        kind = cluster["kind"]
        entry = entries[kind]
        _exact(entry, ("path", "cases", "evidence"), "generate")
        if (entry["path"] != kind
                or entry["cases"] != list(KIND_CASES[kind])
                or not _one(entry["evidence"], ("confirmed", "unconfirmed"))):
            _fail("generate")
        bundles[kind] = {
            "path": kind,
            "cases": list(KIND_CASES[kind]),
            "evidence": entry["evidence"],
        }
    return {
        "schema": CANDIDATE_MANIFEST_SCHEMA,
        "clusters": [dict(cluster) for cluster in clusters],
        "clusters_digest": _digest(clusters),
        "bundles": bundles,
        "skipped": [dict(row) for row in skipped],
    }


def _plain_dir(path):
    return (path.is_dir() and not path.is_symlink()
            and not getattr(path, "is_junction", lambda: False)())


def _plain_file(path):
    return (path.is_file() and not path.is_symlink()
            and not getattr(path, "is_junction", lambda: False)())


def _read_json_file(path, stage):
    if not _plain_file(path):
        _fail(stage, "missing output")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        _fail(stage, "missing output")
    return parse_json(text, stage)


def _context_parts(name, stage):
    parts = name.split("/") if _str(name) else []
    if (not parts or "\\" in name or ":" in name or "\0" in name
            or any(part in ("", ".", "..") for part in parts)):
        _fail(stage, "invalid bundle")
    return parts


def _read_context(folder, names, stage):
    ctx = folder / "context"
    if not _plain_dir(ctx) or not names:
        _fail(stage, "invalid bundle")
    expected_dirs = set()
    for name in names:
        parts = _context_parts(name, stage)
        for index in range(1, len(parts)):
            expected_dirs.add("/".join(parts[:index]))
    files = set()
    dirs = set()
    for path in ctx.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            _fail(stage, "invalid bundle")
        relative = path.relative_to(ctx).as_posix()
        if path.is_dir():
            dirs.add(relative)
        elif path.is_file():
            files.add(relative)
        else:
            _fail(stage, "invalid bundle")
    if files != set(names) or dirs != expected_dirs:
        _fail(stage, "invalid bundle")
    context = {}
    for name in sorted(names):
        path = ctx / name
        if not _plain_file(path):
            _fail(stage, "invalid bundle")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            _fail(stage, "invalid bundle")
        context[name] = text.removesuffix("\n")
    return context


def _validate_provenance(prov, cluster, keys, stage):
    _exact(prov, ("schema", "cluster", "cases", "archived_context", "saved_evidence"),
           stage)
    if prov["schema"] != PROVENANCE_SCHEMA:
        _fail(stage, "invalid bundle")
    try:
        prov_cluster = validate_clusters([prov["cluster"]])
    except StageError:
        _fail(stage, "invalid bundle")
    if prov_cluster != [cluster]:
        _fail(stage, "invalid bundle")
    rows = prov["cases"]
    if not isinstance(rows, list) or len(rows) != len(keys):
        _fail(stage, "invalid bundle")
    projected_rows = []
    for row, key in zip(rows, keys):
        _exact(row, PROV_ROW_FIELDS, stage)
        suite, case_id = key.split("/", 1)
        if (row["key"] != key or row["suite"] != suite or row["id"] != case_id
                or not _str(row["source"]) or row["fixture"] != suite + ".json"
                or not _hex(row["fixture_digest"])):
            _fail(stage, "invalid bundle")
        projected_rows.append({field: row[field] for field in PROV_ROW_FIELDS})
    arch = prov["archived_context"]
    _exact(arch, ("root", "version", "before_version", "files", "before_files"), stage)
    for field in ("root", "version", "before_version"):
        if not _str(arch[field]):
            _fail(stage, "invalid bundle")
    maps = {}
    for field in ("files", "before_files"):
        mapping = arch[field]
        if not isinstance(mapping, dict) or not mapping:
            _fail(stage, "invalid bundle")
        for name, value in mapping.items():
            _context_parts(name, stage)
            if not _hex(value):
                _fail(stage, "invalid bundle")
        maps[field] = dict(mapping)
    saved = prov["saved_evidence"]
    _exact(saved, ("argv", "holdout"), stage)
    projected_saved = {}
    for suite in ("argv", "holdout"):
        rep = saved[suite]
        _exact(rep, ("before", "after"), stage)
        if (rep["before"] != f"{suite}-before.json"
                or rep["after"] != f"{suite}-after.json"):
            _fail(stage, "invalid bundle")
        projected_saved[suite] = {"before": rep["before"], "after": rep["after"]}
    projected = {
        "schema": PROVENANCE_SCHEMA,
        "cluster": dict(cluster),
        "cases": projected_rows,
        "archived_context": {
            "root": arch["root"], "version": arch["version"],
            "before_version": arch["before_version"],
            "files": maps["files"], "before_files": maps["before_files"],
        },
        "saved_evidence": projected_saved,
    }
    return projected, maps["files"]


def _validate_bundle(folder, cluster, stage):
    kind = cluster["kind"]
    keys = list(KIND_CASES[kind])
    if not _plain_dir(folder):
        _fail(stage, "missing output")
    try:
        names = [path.name for path in folder.iterdir()]
    except OSError:
        _fail(stage, "missing output")
    if len(names) != len(set(names)) or set(names) != set(BUNDLE_FILES) | {"context", "evidence.json"}:
        _fail(stage, "invalid bundle")
    prov = _validate_provenance(
        _read_json_file(folder / "provenance.json", stage), cluster, keys, stage)
    prov, prov_files = prov
    context = _read_context(folder, set(prov_files), stage)
    for name, expected_digest in prov_files.items():
        if _digest(context[name]) != expected_digest:
            _fail(stage, "invalid bundle")
    raw_cases = _read_json_file(folder / "cases.json", stage)
    if not isinstance(raw_cases, list) or len(raw_cases) != len(keys):
        _fail(stage, "invalid bundle")
    cases = []
    for item, key, row in zip(raw_cases, keys, prov["cases"]):
        if not isinstance(item, dict) or set(item) != set(CASE_FIELDS):
            _fail(stage, "invalid bundle")
        suite, case_id = key.split("/", 1)
        if (item["key"] != key or item["suite"] != suite or item["id"] != case_id
                or not _str(item["source"]) or not _str(item["request"])
                or item["source"] != row["source"]):
            _fail(stage, "invalid bundle")
        cases.append({field: item[field] for field in CASE_FIELDS})
    expected = _read_json_file(folder / "expected.json", stage)
    tools = _read_json_file(folder / "tools.json", stage)
    if not isinstance(expected, dict) or set(expected) != set(keys):
        _fail(stage, "invalid bundle")
    if not isinstance(tools, dict) or set(tools) != set(keys):
        _fail(stage, "invalid bundle")
    for key in keys:
        argv = expected[key]
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(value, str) for value in argv)):
            _fail(stage, "invalid bundle")
        replies = tools[key]
        if (not isinstance(replies, dict) or not replies
                or not all(_str(name) and _str(value)
                           for name, value in replies.items())):
            _fail(stage, "invalid bundle")
    digest = _digest({
        "provenance": prov,
        "cases": cases,
        "expected": expected,
        "tools": tools,
        "context": context,
    })
    evidence = _validate_result(
        _read_json_file(folder / "evidence.json", stage),
        kind, digest, keys, expected, stage)
    return {"digest": digest, "expected": expected, "evidence": evidence}


def _validate_arm(arm, stage):
    if not isinstance(arm, dict) or not ARM_REQ <= set(arm) or not set(arm) <= ARM_KEYS:
        _fail(stage)
    saved = arm["saved_status"]
    regraded = arm["regraded"]
    answer = arm["answer"]
    verdict = arm["verdict"]
    reason = arm["reason"]
    if saved is not None and not _one(saved, STATUSES):
        _fail(stage)
    if regraded is not None and not _one(regraded, STATUSES):
        _fail(stage)
    if answer is not None and not valid_answer(answer):
        _fail(stage)
    if not _one(verdict, ("graded", "unconfirmed")):
        _fail(stage)
    if reason is not None and not _one(reason, ARM_ALLOWED):
        _fail(stage)
    if verdict == "graded":
        if (reason is not None or not _one(regraded, ("wrong", "pass"))
                or saved != regraded):
            _fail(stage)
    elif reason is None:
        _fail(stage)
    out = {
        "saved_status": saved,
        "regraded": regraded,
        "answer": None if answer is None else list(answer),
        "verdict": verdict,
        "reason": reason,
    }
    for name in ("unexpected_flags", "missing_flags"):
        if name in arm:
            values = arm[name]
            if (not isinstance(values, list)
                    or not all(isinstance(value, str)
                               and value.startswith("--") for value in values)):
                _fail(stage)
            out[name] = list(values)
    return out


def _validate_result(value, kind, digest, keys, expected, stage):
    if (not isinstance(value, dict) or not RESULT_REQ <= set(value)
            or not set(value) <= RESULT_REQ | {"reason"}):
        _fail(stage)
    if (value["schema"] != EVIDENCE_SCHEMA or value["bundle"] != kind
            or value["bundle_digest"] != digest):
        _fail(stage)
    if not _one(value["verdict"], ("confirmed", "unconfirmed")):
        _fail(stage)
    if "reason" in value:
        if (value["verdict"] != "unconfirmed"
                or not _one(value["reason"], BLOCK_REASONS)):
            _fail(stage)
    rows = value["cases"]
    if not isinstance(rows, list) or len(rows) != len(keys):
        _fail(stage)
    cases = []
    for row, key in zip(rows, keys):
        _exact(row, CASE_KEYS, stage)
        suite, case_id = key.split("/", 1)
        if row["key"] != key or row["suite"] != suite or row["id"] != case_id:
            _fail(stage)
        case_expected = row["expected"]
        if (not isinstance(case_expected, list) or not case_expected
                or not all(isinstance(item, str) for item in case_expected)
                or case_expected != expected[key]):
            _fail(stage)
        before = _validate_arm(row["before"], stage)
        after = _validate_arm(row["after"], stage)
        verdict = row["verdict"]
        reason = row["reason"]
        if not _one(verdict, ("confirmed", "unconfirmed")):
            _fail(stage)
        if reason is not None and not _one(reason, CASE_REASONS):
            _fail(stage)
        if verdict == "confirmed":
            if (reason is not None or before["verdict"] != "graded"
                    or after["verdict"] != "graded"
                    or before["regraded"] != "wrong"
                    or after["regraded"] != "pass"):
                _fail(stage)
            if not confirmed_answers_valid(suite, case_id, before, after):
                _fail(stage, "invalid bundle")
        elif reason is None:
            _fail(stage)
        cases.append({
            "key": row["key"], "suite": row["suite"], "id": row["id"],
            "expected": list(case_expected), "before": before, "after": after,
            "verdict": verdict, "reason": reason,
        })
    derived = "confirmed" if all(
        row["verdict"] == "confirmed" for row in cases) else "unconfirmed"
    if value["verdict"] != derived:
        _fail(stage)
    out = {
        "schema": EVIDENCE_SCHEMA,
        "bundle": kind,
        "bundle_digest": digest,
        "verdict": value["verdict"],
        "cases": cases,
    }
    if "reason" in value:
        out["reason"] = value["reason"]
    return out


def validate_disk(bundles, manifest, clusters):
    if not _plain_dir(bundles):
        _fail("generate", "missing output")
    selected, _, _ = _selection(clusters)
    kinds = [cluster["kind"] for cluster in selected]
    expected_entries = {"manifest.json"} | set(kinds)
    try:
        names = [path.name for path in bundles.iterdir()]
    except OSError:
        _fail("generate", "missing output")
    if len(names) != len(set(names)) or set(names) != expected_entries:
        _fail("generate", "invalid bundle output")
    disk_manifest = _read_json_file(bundles / "manifest.json", "generate")
    if validate_manifest(disk_manifest, clusters) != manifest:
        _fail("generate", "invalid bundle output")
    disk = {}
    for cluster in selected:
        kind = cluster["kind"]
        folder = bundles / kind
        info = _validate_bundle(folder, cluster, "generate")
        if manifest["bundles"][kind]["evidence"] != info["evidence"]["verdict"]:
            _fail("generate", "invalid bundle output")
        disk[kind] = info
    return disk


def validate_regrade(value, expected, selected, unmapped, disk):
    kinds = [cluster["kind"] for cluster in selected]
    issues = ["unmapped-cluster:" + kind for kind in unmapped]
    keys = {"schema", "verdict", "bundles"} | ({"issues"} if issues else set())
    if not isinstance(value, dict) or set(value) != keys:
        _fail("regrade")
    if value["schema"] != REGRADE_SCHEMA:
        _fail("regrade")
    if not _one(value["verdict"], ("confirmed", "unconfirmed")):
        _fail("regrade")
    if value["verdict"] != expected:
        _fail("regrade", "verdict does not match exit")
    if issues and value["issues"] != issues:
        _fail("regrade")
    bundles = value["bundles"]
    if not isinstance(bundles, dict) or set(bundles) != set(kinds):
        _fail("regrade")
    projected = {}
    for kind in kinds:
        result = _validate_result(
            bundles[kind], kind, disk[kind]["digest"], list(KIND_CASES[kind]),
            disk[kind]["expected"], "regrade")
        if result != disk[kind]["evidence"]:
            _fail("regrade")
        projected[kind] = result
    derived = "confirmed" if (
        kinds and not issues
        and all(row["verdict"] == "confirmed" for row in projected.values())
    ) else "unconfirmed"
    if value["verdict"] != derived:
        _fail("regrade")
    out = {
        "schema": REGRADE_SCHEMA,
        "verdict": value["verdict"],
        "bundles": projected,
    }
    if issues:
        out["issues"] = list(issues)
    return out
