#!/usr/bin/env python3
"""Run the offline fleet learning pipeline from raw inputs to regraded bundles."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from learn_validate import (
    ARM_ALLOWED, ARM_KEYS, ARM_REASONS, ARM_REQ, BLOCK_REASONS,
    BUNDLE_FILES, CANDIDATE_MANIFEST_SCHEMA, CASE_FIELDS, CASE_KEYS,
    CASE_REASONS, EVIDENCE_SCHEMA, EVENT_FIELDS, FIELDS, HEX64, KINDS,
    KIND_CASES, PRIORITIES, PROVENANCE_SCHEMA, PROV_ROW_FIELDS,
    REGRADE_SCHEMA, RESULT_REQ, SESSION_RE, SOURCES, STATUSES,
    StageError, _digest, _fail, _selection, parse_json, validate_clusters,
    validate_disk, validate_events, validate_manifest, validate_regrade,
)

SCHEMA = "fleet-learning-report/1"
STAGES = (
    ("collect", "collect.py"),
    ("inner", "inner.py"),
    ("cluster", "cluster.py"),
    ("candidate", "candidate.py"),
)
SCRIPT_DIR = Path(__file__).resolve().parent


class LearnError(Exception):
    """A safe, sanitized pipeline error."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def write_json(path, value):
    try:
        text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    except (OSError, UnicodeError):
        raise LearnError("cannot write output artifact") from None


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

    inner_rows = validate_events(
        parse_json(run_stage(fleet / "inner.py", paths, "inner"), "inner"),
        "inner")
    write_json(out / "inner.json", inner_rows)
    events = _merge_events(collected, inner_rows)
    write_json(out / "events.json", events)

    clusters = validate_clusters(parse_json(
        run_stage(fleet / "cluster.py", [out / "events.json"], "cluster"),
        "cluster"))
    write_json(out / "clusters.json", clusters)
    selected, _, unmapped = _selection(clusters)

    bundles = out / "bundles"
    manifest = validate_manifest(parse_json(run_stage(
        fleet / "candidate.py",
        ["generate", out / "clusters.json", "--out", bundles],
        "generate"), "generate"), clusters)
    disk = validate_disk(bundles, manifest, clusters)

    process = invoke(
        fleet / "candidate.py", ["regrade", bundles], "regrade")
    if process.returncode not in (0, 1):
        raise StageError("regrade", f"exit {process.returncode}")
    expected = "confirmed" if process.returncode == 0 else "unconfirmed"
    regrade = validate_regrade(
        parse_json(process.stdout, "regrade"), expected, selected, unmapped, disk)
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
