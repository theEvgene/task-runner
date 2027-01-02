#!/usr/bin/env python3
"""Run the offline fleet learning pipeline from raw inputs to regraded bundles."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

SCHEMA = "fleet-learning-report/1"
CANDIDATE_MANIFEST_SCHEMA = "fleet-replay-bundles/1"
REGRADE_SCHEMA = "fleet-candidate-regrade/1"
STAGES = (
    ("collect", "collect.py"),
    ("inner", "inner.py"),
    ("cluster", "cluster.py"),
    ("candidate", "candidate.py"),
)
FIELDS = ("session", "kind", "source", "critical", "regression")
EVENT_FIELDS = frozenset(FIELDS)
KINDS = frozenset(("jira-compact", "lan-timeout", "missing-command", "generic"))
SOURCES = frozenset(("codex", "t3", "journal", "review", "user"))
PRIORITIES = ("observe", "candidate", "required", "urgent")
SESSION_RE = re.compile(r"[0-9a-f]{64}")
SCRIPT_DIR = Path(__file__).resolve().parent


class LearnError(Exception):
    """A safe, sanitized pipeline error."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class StageError(Exception):
    """A named stage failure without untrusted diagnostics."""

    def __init__(self, stage, reason):
        super().__init__(reason)
        self.stage = stage
        self.reason = reason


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
        raise StageError(stage, "invalid JSON")
    try:
        return json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (ValueError, TypeError):
        raise StageError(stage, "invalid JSON") from None


def write_json(path, value):
    try:
        text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    except (OSError, UnicodeError):
        raise LearnError("cannot write output artifact") from None


def validate_events(value, stage):
    if not isinstance(value, list):
        raise StageError(stage, "invalid event records")
    result = []
    for record in value:
        if not isinstance(record, dict) or set(record) != EVENT_FIELDS:
            raise StageError(stage, "invalid event records")
        session = record["session"]
        if (not isinstance(session, str)
                or not SESSION_RE.fullmatch(session)):
            raise StageError(stage, "invalid event records")
        if (not isinstance(record["kind"], str)
                or record["kind"] not in KINDS
                or not isinstance(record["source"], str)
                or record["source"] not in SOURCES
                or type(record["critical"]) is not bool
                or type(record["regression"]) is not bool):
            raise StageError(stage, "invalid event records")
        result.append({field: record[field] for field in FIELDS})
    return result


def _inner_rows(value):
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return next((value[key] for key in ("events", "records", "rows")
                     if isinstance(value.get(key), list)), None)
    return None


def _is_event_container(value):
    rows = _inner_rows(value)
    return rows is not None and all(
        isinstance(row, dict) and set(row) == EVENT_FIELDS for row in rows)


def _inner_event_rows(value):
    rows = _inner_rows(value)
    if not rows:
        return []
    if all(isinstance(row, dict) and set(row) == EVENT_FIELDS for row in rows):
        return validate_events(rows, "inner")
    if any(isinstance(row, dict) and set(row) & EVENT_FIELDS for row in rows):
        raise StageError("inner", "invalid event records")
    return []


def validate_clusters(value):
    if not isinstance(value, list):
        raise StageError("cluster", "invalid clusters")
    result = []
    seen = set()
    for row in value:
        if (not isinstance(row, dict)
                or set(row) != {"kind", "sessions", "priority"}):
            raise StageError("cluster", "invalid clusters")
        kind = row["kind"]
        sessions = row["sessions"]
        priority = row["priority"]
        if (not isinstance(kind, str) or not kind.strip()
                or kind != kind.strip()
                or type(sessions) is not int or sessions < 1
                or priority not in PRIORITIES or kind in seen):
            raise StageError("cluster", "invalid clusters")
        seen.add(kind)
        result.append({"kind": kind, "sessions": sessions, "priority": priority})
    return result


def validate_manifest(value):
    if not isinstance(value, dict):
        raise StageError("generate", "invalid JSON report")
    if ("schema" in value
            and value["schema"] != CANDIDATE_MANIFEST_SCHEMA):
        raise StageError("generate", "invalid report schema")


def validate_regrade(value, expected):
    if not isinstance(value, dict):
        raise StageError("regrade", "invalid JSON report")
    if value.get("verdict") not in ("confirmed", "unconfirmed"):
        raise StageError("regrade", "invalid verdict")
    if value["verdict"] != expected:
        raise StageError("regrade", "verdict does not match exit")
    if ("schema" in value
            and value["schema"] != REGRADE_SCHEMA):
        raise StageError("regrade", "invalid report schema")


def run_command(script, args):
    return subprocess.run(
        [sys.executable, str(script), *[str(arg) for arg in args]],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def invoke(script, args, stage):
    try:
        return run_command(script, [str(arg) for arg in args])
    except OSError:
        raise StageError(stage, "cannot execute stage") from None


def run_stage(script, args, stage):
    process = invoke(script, args, stage)
    if process.returncode != 0:
        raise StageError(stage, f"exit {process.returncode}")
    return process.stdout


def require_scripts(fleet_dir):
    missing = [name for _, name in STAGES
               if not (fleet_dir / name).is_file()]
    if missing:
        raise LearnError("missing stage: " + ", ".join(missing))


def digest_file(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        raise LearnError("cannot read output artifact") from None


def _merge_events(collected, inner):
    merged = []
    seen = set()
    for record in (*collected, *inner):
        key = tuple(record[field] for field in FIELDS)
        if key not in seen:
            seen.add(key)
            merged.append(dict(record))
    return merged


def run_pipeline(inputs, out_dir, fleet_dir=None):
    paths = [str(value) for value in inputs]
    if not paths:
        raise LearnError("missing input files")
    if any(path == "-" for path in paths):
        raise LearnError("stdin input is not supported")
    out = Path(out_dir)
    if out.exists() or out.is_symlink():
        raise LearnError("output path already exists")
    fleet = SCRIPT_DIR if fleet_dir is None else Path(fleet_dir)
    require_scripts(fleet)
    try:
        out = out.resolve()
        out.mkdir(parents=True)
    except OSError:
        raise LearnError("cannot create output directory") from None

    collected = validate_events(
        parse_json(run_stage(fleet / "collect.py", paths, "collect"), "collect"),
        "collect")
    write_json(out / "collect.json", collected)

    inner_value = parse_json(
        run_stage(fleet / "inner.py", paths, "inner"), "inner")
    inner_rows = _inner_event_rows(inner_value)
    inner_artifact = inner_rows if _is_event_container(inner_value) else inner_value
    write_json(out / "inner.json", inner_artifact)
    events = _merge_events(collected, inner_rows)
    write_json(out / "events.json", events)

    clusters = validate_clusters(parse_json(
        run_stage(fleet / "cluster.py", [out / "events.json"], "cluster"),
        "cluster"))
    write_json(out / "clusters.json", clusters)

    bundles = out / "bundles"
    generated = parse_json(run_stage(
        fleet / "candidate.py",
        ["generate", out / "clusters.json", "--out", bundles],
        "generate"), "generate")
    validate_manifest(generated)
    manifest = bundles / "manifest.json"
    if not bundles.is_dir() or not manifest.is_file():
        raise StageError("generate", "missing output")
    try:
        parse_json(manifest.read_text(encoding="utf-8"), "generate")
    except (OSError, UnicodeError):
        raise StageError("generate", "missing output") from None

    process = invoke(
        fleet / "candidate.py", ["regrade", bundles], "regrade")
    if process.returncode not in (0, 1):
        raise StageError("regrade", f"exit {process.returncode}")
    expected = "confirmed" if process.returncode == 0 else "unconfirmed"
    regrade = parse_json(process.stdout, "regrade")
    validate_regrade(regrade, expected)
    write_json(out / "regrade.json", regrade)

    artifact_names = {
        "collect": "collect.json",
        "inner": "inner.json",
        "events": "events.json",
        "clusters": "clusters.json",
        "manifest": "bundles/manifest.json",
        "regrade": "regrade.json",
    }
    report = {
        "schema": SCHEMA,
        "verdict": expected,
        "stages": {
            "collect": {"status": "completed", "events": len(collected)},
            "inner": {"status": "completed", "events": len(inner_rows)},
            "cluster": {"status": "completed", "clusters": len(clusters)},
            "generate": {"status": "completed"},
            "regrade": {"status": expected},
        },
        "artifacts": {
            **artifact_names,
            "bundles": "bundles",
            "report": "report.json",
        },
        "digests": {
            key: digest_file(out / relative)
            for key, relative in artifact_names.items()
        },
    }
    write_json(out / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the offline fleet learning pipeline.")
    parser.add_argument(
        "files", nargs="+", metavar="FILE",
        help="JSONL or JSON session input files")
    parser.add_argument(
        "--out", required=True, metavar="NEW_DIR",
        help="new directory for sanitized artifacts")
    args = parser.parse_args(argv)
    try:
        report = run_pipeline(args.files, args.out)
    except LearnError as exc:
        print(f"learn: {exc.message}", file=sys.stderr)
        return 2
    except StageError as exc:
        print(f"learn: stage {exc.stage} failed: {exc.reason}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["verdict"] == "confirmed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
