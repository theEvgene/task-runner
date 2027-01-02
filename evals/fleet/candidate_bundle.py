"""Canonical archived replay bundle inputs and drift checks."""
import replay

CONTEXT_BEFORE = "ec16e68b"
CONTEXT_AFTER = "0f7298d4"
PROVENANCE_SCHEMA = "fleet-candidate-provenance/1"
SUITES = ("argv", "holdout")
KIND_CASES = {
    "jira-compact": (("argv", "fields"), ("holdout", "read")),
    "lan-timeout": (("argv", "file"), ("holdout", "files")),
}
SPECIFIC_FLAGS = {
    "jira-compact": (frozenset(("--compact",)), frozenset(("--fields",))),
    "lan-timeout": (
        frozenset(("--timeout-seconds", "--artifact")),
        frozenset(("--timeout", "--return-file")),
    ),
}
SPECIFIC_DEFECT = {
    "jira-compact": "--compact",
    "lan-timeout": "--timeout-seconds",
}
CASE_FIELDS = ("key", "suite", "id", "source", "request")


def fixture_rows():
    return {suite: replay.paired_cases(suite) for suite in SUITES}


def find_fixture(rows, suite, case_id):
    matches = [row for row in rows[suite] if row[0] == case_id]
    if len(matches) != 1:
        raise ValueError(f"missing or duplicate fixture {suite}/{case_id}")
    return matches[0]


def tool_reply(tools):
    if list(tools) == ["help"]:
        return tools["help"]
    return "\n".join(f"{name}: {reply}" for name, reply in tools.items())


def ordered_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return (list(left) == list(right)
                and all(ordered_equal(left[key], right[key]) for key in left))
    if isinstance(left, list):
        return (len(left) == len(right)
                and all(ordered_equal(a, b) for a, b in zip(left, right)))
    return left == right


def bundle_data(cluster, fixtures, before_context, after_context):
    kind = cluster["kind"]
    cases = []
    provenance_cases = []
    expected = {}
    tools = {}
    for suite, case_id in KIND_CASES[kind]:
        row = find_fixture(fixtures, suite, case_id)
        key = f"{suite}/{case_id}"
        cases.append({
            "key": key,
            "suite": suite,
            "id": case_id,
            "source": row[1],
            "request": row[2],
        })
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


def canonical_bundle(cluster):
    fixtures = fixture_rows()
    before_context = replay.historical(argv=True, version=CONTEXT_BEFORE)
    after_context = replay.historical(argv=True, version=CONTEXT_AFTER)
    data = bundle_data(cluster, fixtures, before_context, after_context)
    cases = []
    for item in data["cases"]:
        key = item["key"]
        argv = list(data["expected"][key])
        replies = data["tools"][key]
        reply = tool_reply(replies)
        cases.append({
            **item,
            "expected": argv,
            "tools": replies,
            "tool_reply": reply,
            "row": [item["id"], item["source"], item["request"], reply, list(argv)],
        })
    return data, cases, fixtures, before_context, after_context


def bundle_drift(bundle, canonical, expected_cluster=None, expected_kind=None):
    cluster = bundle.get("cluster")
    kind = cluster.get("kind") if isinstance(cluster, dict) else None
    if expected_kind is not None and kind != expected_kind:
        return "cluster-kind-mismatch"
    if expected_cluster is not None and cluster != expected_cluster:
        return "cluster-mismatch"
    if not ordered_equal(bundle.get("provenance"), canonical["provenance"]):
        return "provenance-mismatch"
    cases = bundle.get("cases")
    if (not isinstance(cases, list)
            or any(not isinstance(case, dict) for case in cases)
            or [{field: case.get(field) for field in CASE_FIELDS} for case in cases]
            != canonical["cases"]):
        return "cases-mismatch"
    if bundle.get("expected") != canonical["expected"]:
        return "expected-mismatch"
    if bundle.get("tools") != canonical["tools"]:
        return "tools-mismatch"
    if not ordered_equal(bundle.get("context"), canonical["context"]):
        return "context-mismatch"
    return None


def evidence_issue(evidence, fixtures, before_context, after_context):
    if not isinstance(evidence, dict):
        return "evidence-invalid"
    hashes = {
        "before": {name: replay.digest(text) for name, text in before_context.items()},
        "after": {name: replay.digest(text) for name, text in after_context.items()},
    }
    for suite in SUITES:
        reports = evidence.get(suite)
        if not isinstance(reports, dict):
            return "evidence-invalid"
        cases_digest = replay.digest(fixtures[suite])
        for arm in ("before", "after"):
            report = reports.get(arm)
            if not isinstance(report, dict) or not isinstance(report.get("results"), list):
                return "evidence-invalid"
            if report.get("cases") != cases_digest:
                return "evidence-cases-mismatch"
            if not ordered_equal(report.get("context"), hashes[arm]):
                return "evidence-context-mismatch"
    return None
