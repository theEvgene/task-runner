"""Generate editable offline replay bundles from clustered fleet failures."""
import argparse
import json
from pathlib import Path
import sys

import replay
from candidate_bundle import (
    CONTEXT_AFTER,
    CONTEXT_BEFORE,
    KIND_CASES,
    PROVENANCE_SCHEMA,
    SPECIFIC_DEFECT,
    SPECIFIC_FLAGS,
    SUITES,
    bundle_data,
    bundle_drift,
    canonical_bundle,
    evidence_issue,
    fixture_rows,
    tool_reply,
)

SCHEMA = "fleet-replay-bundles/1"
EVIDENCE_SCHEMA = "fleet-candidate-evidence/1"
REGRADE_SCHEMA = "fleet-candidate-regrade/1"
PRIORITIES = ("observe", "candidate", "required", "urgent")
KNOWN_STATUSES = frozenset((
    "pass", "wrong", "operation", "arguments", "format",
    "incomplete", "unexpected_tool",
))
BUNDLE_FILES = ("provenance.json", "cases.json", "expected.json", "tools.json")


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key: " + key)
        obj[key] = value
    return obj


def load_json(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(text, object_pairs_hook=unique_object)


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def write_json(path, value):
    write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def validate_clusters(value):
    if not isinstance(value, list):
        raise ValueError("clusters must be a JSON array")
    result = []
    seen = set()
    expected = {"kind", "sessions", "priority"}
    for number, row in enumerate(value, 1):
        if not isinstance(row, dict):
            raise ValueError(f"cluster {number}: expected an object")
        if set(row) != expected:
            raise ValueError(f"cluster {number}: expected kind, sessions, priority")
        kind = row["kind"]
        if not isinstance(kind, str) or not kind.strip() or kind != kind.strip():
            raise ValueError(f"cluster {number}: kind must be a non-empty string")
        sessions = row["sessions"]
        if type(sessions) is not int or sessions < 1:
            raise ValueError(f"cluster {number}: sessions must be a positive integer")
        priority = row["priority"]
        if priority not in PRIORITIES:
            raise ValueError(f"cluster {number}: invalid priority")
        if kind in seen:
            raise ValueError(f"cluster {number}: duplicate kind {kind}")
        seen.add(kind)
        result.append({"kind": kind, "sessions": sessions, "priority": priority})
    return result


def load_clusters(path):
    if str(path) == "-":
        value = json.loads(sys.stdin.read(), object_pairs_hook=unique_object)
    else:
        value = load_json(path)
    return validate_clusters(value)


def load_evidence(evidence_dir=replay.HERE):
    root = Path(evidence_dir)
    evidence = {}
    for suite in SUITES:
        evidence[suite] = {}
        for arm in ("before", "after"):
            name = f"{suite}-{arm}.json"
            report = load_json(root / name)
            if not isinstance(report, dict) or not isinstance(report.get("results"), list):
                raise ValueError(f"invalid evidence report {name}")
            evidence[suite][arm] = report
    return evidence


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


def read_bundle(path):
    folder = Path(path)
    if not folder.is_dir():
        raise ValueError("bundle is not a directory")
    loaded = {}
    for name in BUNDLE_FILES:
        file = folder / name
        if file.is_symlink() or not file.is_file():
            raise ValueError(f"invalid bundle file {name}")
        loaded[name] = load_json(file)
    provenance = loaded["provenance.json"]
    if (not isinstance(provenance, dict) or provenance.get("schema") != PROVENANCE_SCHEMA
            or not isinstance(provenance.get("cluster"), dict)):
        raise ValueError("invalid provenance.json")
    cluster = validate_clusters([provenance["cluster"]])[0]
    archived_context = provenance.get("archived_context")
    context_names = (archived_context.get("files")
                     if isinstance(archived_context, dict) else None)
    if not isinstance(context_names, dict) or not context_names:
        raise ValueError("invalid archived context list")
    context = {}
    for name in context_names:
        if not isinstance(name, str) or not name:
            raise ValueError("invalid context file name")
        relative = Path(name)
        file = folder / "context" / relative
        if (relative.is_absolute() or ".." in relative.parts
                or file.is_symlink() or not file.is_file()):
            raise ValueError(f"invalid context file {name}")
        context[name] = file.read_text(encoding="utf-8").removesuffix("\n")

    raw_cases = loaded["cases.json"]
    expected = loaded["expected.json"]
    tools = loaded["tools.json"]
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("cases.json must be a non-empty array")
    if not isinstance(expected, dict) or not isinstance(tools, dict):
        raise ValueError("expected.json and tools.json must be objects")
    cases = []
    keys = set()
    required = {"key", "suite", "id", "source", "request"}
    for item in raw_cases:
        if not isinstance(item, dict) or set(item) != required:
            raise ValueError("invalid case entry")
        if not all(isinstance(item[field], str) and item[field].strip()
                   for field in required):
            raise ValueError("case fields must be non-empty strings")
        if item["suite"] not in SUITES or item["key"] in keys:
            raise ValueError("invalid or duplicate case key")
        keys.add(item["key"])
        if item["key"] != item["suite"] + "/" + item["id"]:
            raise ValueError("case key must equal suite/id")
    if set(expected) != keys or set(tools) != keys:
        raise ValueError("expected and tools keys must match cases")
    for item in raw_cases:
        key = item["key"]
        argv = expected[key]
        replies = tools[key]
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(value, str) for value in argv)):
            raise ValueError(f"invalid expected argv for {key}")
        if (not isinstance(replies, dict) or not replies
                or not all(isinstance(k, str) and k and isinstance(v, str) and v
                           for k, v in replies.items())):
            raise ValueError(f"invalid simulated tools for {key}")
        reply = tool_reply(replies)
        cases.append({
            **item,
            "expected": list(argv),
            "tools": replies,
            "tool_reply": reply,
            "row": [item["id"], item["source"], item["request"], reply, list(argv)],
        })
    # Hash only the editable bundle content, not evidence.json.
    digest = replay.digest({
        "provenance": provenance,
        "cases": [{k: case[k] for k in required} for case in cases],
        "expected": expected,
        "tools": tools,
        "context": context,
    })
    return {
        "folder": folder,
        "provenance": provenance,
        "cluster": cluster,
        "cases": cases,
        "expected": expected,
        "tools": tools,
        "context": context,
        "digest": digest,
    }


def prompt(bundle, key):
    matches = [case for case in bundle["cases"] if case["key"] == key]
    if len(matches) != 1:
        raise ValueError("unknown case key")
    case = matches[0]
    text = "\n".join(f"# {name}\n{value}" for name, value in bundle["context"].items()
                     if name != "system.md")
    return text + f"\nRequest: {case['request']}\nTool reply: {case['tool_reply']}"


def _flags(argv):
    if not isinstance(argv, list):
        return set()
    return {value for value in argv[2::2]
            if isinstance(value, str) and value.startswith("--")}


def _parse_answer(answers):
    if not isinstance(answers, list) or len(answers) != 1:
        return None
    try:
        answer = json.loads(answers[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(answer, list) or not all(isinstance(v, str) for v in answer):
        return None
    return answer


def _grade_row(case, row):
    result = {"saved_status": None, "regraded": None, "answer": None,
              "verdict": "unconfirmed", "reason": None}
    if not isinstance(row, dict):
        result["reason"] = "missing-row"
        return result
    saved = row.get("status")
    result["saved_status"] = saved
    if saved not in KNOWN_STATUSES:
        result["reason"] = "unknown-status"
        return result
    if saved in ("incomplete", "unexpected_tool"):
        result["reason"] = "incomplete-status"
        return result
    answers = row.get("answers")
    if not isinstance(answers, list) or not all(isinstance(a, str) for a in answers):
        result["reason"] = "incomplete-answer"
        return result
    result["answer"] = _parse_answer(answers)
    code = row.get("exit")
    if type(code) is not int:
        code = 1
    events = [{"type": "item.completed",
               "item": {"type": "agent_message", "text": answer}}
              for answer in answers]
    events.append({"type": "turn.completed"})
    graded = replay.grade(case["row"], events, code)
    result["regraded"] = graded
    if graded not in ("pass", "wrong"):
        result["reason"] = "incomplete-grade"
    elif graded != saved:
        result["reason"] = "status-mismatch"
    else:
        result["verdict"] = "graded"
    return result


def regrade_case(bundle, case, before_row, after_row):
    before = _grade_row(case, before_row)
    after = _grade_row(case, after_row)
    result = {
        "key": case["key"],
        "suite": case["suite"],
        "id": case["id"],
        "expected": case["expected"],
        "before": before,
        "after": after,
        "verdict": "unconfirmed",
        "reason": None,
    }
    for arm, graded in (("before", before), ("after", after)):
        if graded["verdict"] != "graded":
            result["reason"] = f"{arm}-{graded['reason']}"
            return result
    if before["regraded"] != "wrong":
        result["reason"] = "before-not-wrong"
        return result
    if after["regraded"] != "pass":
        result["reason"] = "after-not-pass"
        return result
    kind = bundle["cluster"]["kind"]
    forbidden, required = SPECIFIC_FLAGS.get(kind, (frozenset(), frozenset()))
    if not forbidden and not required:
        result["reason"] = "unknown-kind"
        return result
    if before["answer"] is None or after["answer"] is None:
        result["reason"] = "answer-not-argv"
        return result
    before_flags = _flags(before["answer"])
    after_flags = _flags(after["answer"])
    expected_flags = _flags(case["expected"])
    unexpected = sorted(before_flags & forbidden)
    missing = sorted(expected_flags - before_flags)
    before["unexpected_flags"] = unexpected
    before["missing_flags"] = missing
    after["unexpected_flags"] = sorted(after_flags & forbidden)
    after["missing_flags"] = sorted(expected_flags - after_flags)
    specific = SPECIFIC_DEFECT[kind]
    if before["answer"][:2] != case["expected"][:2]:
        result["reason"] = "wrong-command"
    elif specific not in before_flags:
        result["reason"] = "specific-flag-miss-absent"
    elif (after["unexpected_flags"] or after["missing_flags"]
          or required - after_flags):
        result["reason"] = "specific-flag-still-present"
    else:
        result["verdict"] = "confirmed"
    return result


def _find_row(report, case_id):
    rows = [row for row in report["results"]
            if isinstance(row, dict) and row.get("id") == case_id]
    if not rows:
        return None, "missing-row"
    if len(rows) != 1:
        return None, "duplicate-row"
    return rows[0], None


def _arm(reason):
    return {"saved_status": None, "regraded": None, "answer": None,
            "verdict": "unconfirmed", "reason": reason}


def _blocked_result(kind, digest, cases, reason):
    return {
        "schema": EVIDENCE_SCHEMA,
        "bundle": kind,
        "bundle_digest": digest,
        "verdict": "unconfirmed",
        "reason": reason,
        "cases": [{
            "key": case["key"], "suite": case["suite"], "id": case["id"],
            "expected": case["expected"],
            "before": _arm(reason), "after": _arm(reason),
            "verdict": "unconfirmed", "reason": reason,
        } for case in cases],
    }


def regrade_bundle(bundle, evidence, expected_cluster=None, expected_kind=None):
    cluster = bundle.get("cluster") if isinstance(bundle, dict) else None
    kind = cluster.get("kind") if isinstance(cluster, dict) else None
    digest = bundle.get("digest") if isinstance(bundle, dict) else None
    if kind not in KIND_CASES:
        fallback = bundle.get("cases", []) if isinstance(bundle, dict) else []
        return _blocked_result(kind, digest, fallback, "unknown-kind")
    try:
        canonical, cases, fixtures, before_ctx, after_ctx = canonical_bundle(cluster)
    except (ValueError, KeyError, TypeError):
        return _blocked_result(kind, digest, bundle.get("cases", []),
                               "canonical-unavailable")
    drift = bundle_drift(bundle, canonical, expected_cluster, expected_kind)
    if drift:
        return _blocked_result(kind, digest, cases, drift)
    issue = evidence_issue(evidence, fixtures, before_ctx, after_ctx)
    if issue:
        return _blocked_result(kind, digest, cases, issue)
    results = []
    for case in cases:
        suite = case["suite"]
        before_row, before_error = _find_row(evidence[suite]["before"], case["id"])
        after_row, after_error = _find_row(evidence[suite]["after"], case["id"])
        if before_error or after_error:
            before = _grade_row(case, before_row)
            after = _grade_row(case, after_row)
            reason = (f"before-{before_error}" if before_error
                      else f"after-{after_error}")
            if before_error:
                before["reason"] = before_error
            if after_error:
                after["reason"] = after_error
            results.append({
                "key": case["key"], "suite": suite, "id": case["id"],
                "expected": case["expected"], "before": before, "after": after,
                "verdict": "unconfirmed", "reason": reason,
            })
        else:
            results.append(regrade_case(bundle, case, before_row, after_row))
    verdict = "confirmed" if all(case["verdict"] == "confirmed" for case in results) else "unconfirmed"
    return {
        "schema": EVIDENCE_SCHEMA,
        "bundle": kind,
        "bundle_digest": digest,
        "verdict": verdict,
        "cases": results,
    }


def regrade_bundles(bundles_dir, evidence_dir=replay.HERE):
    root = Path(bundles_dir)
    manifest = load_json(root / "manifest.json")
    if (not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA
            or not isinstance(manifest.get("clusters"), list)
            or not isinstance(manifest.get("bundles"), dict)):
        raise ValueError("invalid bundle manifest")
    clusters = validate_clusters(manifest["clusters"])
    selected, skipped, unmapped = _selection(clusters)
    issues = []
    if manifest.get("clusters_digest") != replay.digest(clusters):
        issues.append("clusters-digest-mismatch")
    if manifest.get("skipped") != skipped:
        issues.append("skipped-mismatch")
    for kind in unmapped:
        issues.append("unmapped-cluster:" + kind)
    entries = manifest["bundles"]
    expected_kinds = [cluster["kind"] for cluster in selected]
    if set(entries) != set(expected_kinds):
        issues.append("bundles-mismatch")
    evidence = load_evidence(evidence_dir)
    results = {}
    for cluster in selected:
        kind = cluster["kind"]
        entry = entries.get(kind)
        canonical_keys = [f"{suite}/{case_id}" for suite, case_id in KIND_CASES[kind]]
        entry_issue = None
        if not isinstance(entry, dict) or set(entry) != {"path", "cases", "evidence"}:
            entry_issue = "manifest-entry-invalid"
        elif entry.get("path") != kind:
            entry_issue = "manifest-path-mismatch"
        elif entry.get("cases") != canonical_keys:
            entry_issue = "manifest-cases-mismatch"
        elif entry.get("evidence") not in ("confirmed", "unconfirmed"):
            entry_issue = "manifest-entry-invalid"
        if entry_issue:
            issues.append(f"{entry_issue}:{kind}")
            try:
                cases = canonical_bundle(cluster)[1]
            except (ValueError, KeyError, TypeError):
                cases = []
            results[kind] = _blocked_result(kind, None, cases, entry_issue)
            continue
        try:
            bundle = read_bundle(root / entry["path"])
        except (OSError, ValueError, TypeError, KeyError):
            issues.append(f"invalid-bundle:{kind}")
            try:
                cases = canonical_bundle(cluster)[1]
            except (ValueError, KeyError, TypeError):
                cases = []
            results[kind] = _blocked_result(kind, None, cases, "invalid-bundle")
            continue
        results[kind] = regrade_bundle(bundle, evidence, cluster, kind)
    verdict = "confirmed" if (results and not issues and all(
        result["verdict"] == "confirmed" for result in results.values())) else "unconfirmed"
    report = {"schema": REGRADE_SCHEMA, "verdict": verdict, "bundles": results}
    if issues:
        report["issues"] = issues
    return report


def generate_bundles(clusters, out_dir, evidence_dir=replay.HERE):
    clusters = validate_clusters(clusters)
    output = Path(out_dir)
    if output.exists():
        raise FileExistsError("output path already exists")
    fixtures = fixture_rows()
    before_context = replay.historical(argv=True, version=CONTEXT_BEFORE)
    after_context = replay.historical(argv=True, version=CONTEXT_AFTER)
    evidence = load_evidence(evidence_dir)
    selected, skipped, _ = _selection(clusters)
    prepared = [(cluster, bundle_data(
        cluster, fixtures, before_context, after_context)) for cluster in selected]
    output.mkdir(parents=True)
    manifest_bundles = {}
    for cluster, data in prepared:
        kind = cluster["kind"]
        folder = output / kind
        folder.mkdir()
        write_json(folder / "provenance.json", data["provenance"])
        write_json(folder / "cases.json", data["cases"])
        write_json(folder / "expected.json", data["expected"])
        write_json(folder / "tools.json", data["tools"])
        for name, text in data["context"].items():
            write_text(folder / "context" / name, text + "\n")
        bundle = read_bundle(folder)
        regraded = regrade_bundle(bundle, evidence)
        write_json(folder / "evidence.json", regraded)
        manifest_bundles[kind] = {
            "path": kind,
            "cases": [case["key"] for case in data["cases"]],
            "evidence": regraded["verdict"],
        }
    manifest = {
        "schema": SCHEMA,
        "clusters": clusters,
        "clusters_digest": replay.digest(clusters),
        "bundles": manifest_bundles,
        "skipped": skipped,
    }
    write_json(output / "manifest.json", manifest)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate and regrade editable offline fleet replay bundles.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    generate = subparsers.add_parser(
        "generate", help="map a cluster array JSON file to editable bundle directories")
    generate.add_argument("clusters", type=Path, help="cluster array JSON file, or - for stdin")
    generate.add_argument("--out", type=Path, required=True, help="new output directory")
    generate.add_argument("--evidence-dir", type=Path, default=replay.HERE,
                          help="directory containing saved *-before/after.json reports")
    regrade = subparsers.add_parser(
        "regrade", help="regrade saved before/after reports against editable bundles")
    regrade.add_argument("bundles", type=Path, help="generated bundle directory")
    regrade.add_argument("--evidence-dir", type=Path, default=replay.HERE,
                         help="directory containing saved *-before/after.json reports")
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            clusters = load_clusters(args.clusters)
            report = generate_bundles(clusters, args.out, args.evidence_dir)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0
        report = regrade_bundles(args.bundles, args.evidence_dir)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["verdict"] == "confirmed" else 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"Incomplete preflight: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
