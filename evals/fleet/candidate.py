"""Generate editable offline replay bundles from clustered fleet failures."""
import argparse
import json
from pathlib import Path
import sys

import replay

SCHEMA = "fleet-replay-bundles/1"
PROVENANCE_SCHEMA = "fleet-candidate-provenance/1"
EVIDENCE_SCHEMA = "fleet-candidate-evidence/1"
REGRADE_SCHEMA = "fleet-candidate-regrade/1"
PRIORITIES = ("observe", "candidate", "required", "urgent")
SUITES = ("argv", "holdout")
CONTEXT_BEFORE = "ec16e68b"
CONTEXT_AFTER = "0f7298d4"
KIND_CASES = {
    "jira-compact": (("argv", "fields"), ("holdout", "read")),
    "lan-timeout": (("argv", "file"), ("holdout", "files")),
}
# Forbidden flags are specific mistakes; required flags must survive the fix.
SPECIFIC_FLAGS = {
    "jira-compact": (frozenset(("--compact",)), frozenset(("--fields",))),
    "lan-timeout": (
        frozenset(("--timeout-seconds", "--artifact")),
        frozenset(("--timeout", "--return-file")),
    ),
}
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


def _fixture_rows():
    return {suite: replay.paired_cases(suite) for suite in SUITES}


def _find_fixture(rows, suite, case_id):
    matches = [row for row in rows[suite] if row[0] == case_id]
    if len(matches) != 1:
        raise ValueError(f"missing or duplicate fixture {suite}/{case_id}")
    return matches[0]


def _bundle_data(cluster, fixtures, before_context, after_context):
    kind = cluster["kind"]
    cases = []
    provenance_cases = []
    expected = {}
    tools = {}
    for suite, case_id in KIND_CASES[kind]:
        row = _find_fixture(fixtures, suite, case_id)
        key = f"{suite}/{case_id}"
        case = {
            "key": key,
            "suite": suite,
            "id": case_id,
            "source": row[1],
            "request": row[2],
        }
        cases.append(case)
        expected[key] = list(row[4])
        tools[key] = {"help": row[3]}
        provenance_cases.append({
            "key": key,
            "suite": suite,
            "id": case_id,
            "source": row[1],
            "fixture": suite + ".json",
            "fixture_digest": replay.digest(fixtures[suite]),
        })
    provenance = {
        "schema": PROVENANCE_SCHEMA,
        "cluster": dict(cluster),
        "cases": provenance_cases,
        "archived_context": {
            "root": "evals/fleet/archive",
            "version": CONTEXT_AFTER,
            "before_version": CONTEXT_BEFORE,
            "files": {name: replay.digest(text) for name, text in after_context.items()},
            "before_files": {name: replay.digest(text) for name, text in before_context.items()},
        },
        "saved_evidence": {
            suite: {
                "before": f"{suite}-before.json",
                "after": f"{suite}-after.json",
            } for suite in SUITES
        },
    }
    return {
        "provenance": provenance,
        "cases": cases,
        "expected": expected,
        "tools": tools,
        "context": after_context,
    }


def _tool_reply(tools):
    if list(tools) == ["help"]:
        return tools["help"]
    return "\n".join(f"{name}: {reply}" for name, reply in tools.items())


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
    context_names = provenance.get("archived_context", {}).get("files")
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
        reply = _tool_reply(replies)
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
    return {value for value in argv if isinstance(value, str) and value.startswith("--")}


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
    if not unexpected and not missing:
        result["reason"] = "specific-flag-miss-absent"
    elif after["unexpected_flags"] or after["missing_flags"] or required - after_flags:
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


def regrade_bundle(bundle, evidence):
    cases = []
    for case in bundle["cases"]:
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
            cases.append({
                "key": case["key"], "suite": suite, "id": case["id"],
                "expected": case["expected"], "before": before, "after": after,
                "verdict": "unconfirmed", "reason": reason,
            })
        else:
            cases.append(regrade_case(bundle, case, before_row, after_row))
    verdict = "confirmed" if all(case["verdict"] == "confirmed" for case in cases) else "unconfirmed"
    return {
        "schema": EVIDENCE_SCHEMA,
        "bundle": bundle["cluster"]["kind"],
        "bundle_digest": bundle["digest"],
        "verdict": verdict,
        "cases": cases,
    }


def regrade_bundles(bundles_dir, evidence_dir=replay.HERE):
    root = Path(bundles_dir)
    manifest = load_json(root / "manifest.json")
    if (not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA
            or not isinstance(manifest.get("bundles"), dict)):
        raise ValueError("invalid bundle manifest")
    evidence = load_evidence(evidence_dir)
    results = {}
    for kind, entry in manifest["bundles"].items():
        relative = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(relative, str) or not relative:
            raise ValueError("invalid bundle manifest entry")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid bundle path")
        bundle = read_bundle(root / path)
        results[kind] = regrade_bundle(bundle, evidence)
    verdict = "confirmed" if results and all(
        result["verdict"] == "confirmed" for result in results.values()) else "unconfirmed"
    return {"schema": REGRADE_SCHEMA, "verdict": verdict, "bundles": results}


def generate_bundles(clusters, out_dir, evidence_dir=replay.HERE):
    clusters = validate_clusters(clusters)
    output = Path(out_dir)
    if output.exists():
        raise FileExistsError("output path already exists")
    fixtures = _fixture_rows()
    before_context = replay.historical(argv=True, version=CONTEXT_BEFORE)
    after_context = replay.historical(argv=True, version=CONTEXT_AFTER)
    evidence = load_evidence(evidence_dir)
    selected = []
    skipped = []
    for cluster in clusters:
        if cluster["priority"] == "observe":
            skipped.append({**cluster, "reason": "observe"})
        elif cluster["kind"] not in KIND_CASES:
            skipped.append({**cluster, "reason": "unmapped-kind"})
        else:
            selected.append(cluster)
    prepared = [(cluster, _bundle_data(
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
