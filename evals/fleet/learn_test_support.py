import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import learn
from learn_saved import saved_answers, trusted_diagnostics

SENTINEL = "RAW-PRIVATE-SENTINEL-7391"


def sid(number):
    return f"{number:064x}"


def event(number, kind="jira-compact", source="codex",
          critical=False, regression=False):
    return {
        "session": sid(number), "kind": kind, "source": source,
        "critical": critical, "regression": regression,
    }


def proc(code, payload, stderr=""):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(returncode=code, stdout=text, stderr=stderr)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def clone(value):
    return json.loads(json.dumps(value))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def edit_json(path, change):
    value = json.loads(path.read_text(encoding="utf-8"))
    change(value)
    write_json(path, value)


def fleet_dir(root, missing=()):
    root.mkdir(parents=True, exist_ok=True)
    for _, name in learn.STAGES:
        if name not in missing:
            (root / name).write_text("# fake stage\n", encoding="utf-8")
    return root


def model(cluster, verdict="confirmed"):
    kind = cluster["kind"]
    keys = list(learn.KIND_CASES[kind])
    context = {"system.md": "system text", "skills/t-lan/SKILL.md": "skill text"}
    cases, expected, tools, prov_rows = [], {}, {}, []
    for key in keys:
        suite, case_id = key.split("/", 1)
        cases.append({"key": key, "suite": suite, "id": case_id,
                      "source": "codex", "request": "request-" + key})
        expected[key] = ["t-lan", "run", "--x", key]
        tools[key] = {"help": "help-" + key}
        prov_rows.append({"key": key, "suite": suite, "id": case_id,
                          "source": "codex", "fixture": suite + ".json",
                          "fixture_digest": "a" * 64})
    prov = {
        "schema": learn.PROVENANCE_SCHEMA, "cluster": dict(cluster),
        "cases": prov_rows,
        "archived_context": {
            "root": "evals/fleet/archive", "version": "0f7298d4",
            "before_version": "ec16e68b",
            "files": {name: digest(text) for name, text in context.items()},
            "before_files": {name: digest("before-" + name) for name in context},
        },
        "saved_evidence": {
            "argv": {"before": "argv-before.json", "after": "argv-after.json"},
            "holdout": {"before": "holdout-before.json", "after": "holdout-after.json"},
        },
    }
    bundle_digest = digest({"provenance": prov, "cases": cases,
                            "expected": expected, "tools": tools,
                            "context": context})
    saved = saved_answers()
    rows = []
    for key in keys:
        suite, case_id = key.split("/", 1)
        before_fixed = saved[(suite, "before")][case_id]
        after_fixed = saved[(suite, "after")][case_id]
        before_diag = trusted_diagnostics(kind, suite, case_id, "before")
        after_diag = trusted_diagnostics(kind, suite, case_id, "after")
        before = {"saved_status": before_fixed["status"],
                  "regraded": before_fixed["status"],
                  "answer": list(before_fixed["answer"]), "verdict": "graded",
                  "reason": None, "unexpected_flags": before_diag["unexpected_flags"],
                  "missing_flags": before_diag["missing_flags"]}
        after = {"saved_status": after_fixed["status"],
                 "regraded": after_fixed["status"],
                 "answer": list(after_fixed["answer"]), "verdict": "graded",
                 "reason": None, "unexpected_flags": after_diag["unexpected_flags"],
                 "missing_flags": after_diag["missing_flags"]}
        if verdict == "confirmed":
            case_verdict, reason = "confirmed", None
        else:
            after = {"saved_status": "wrong", "regraded": "wrong",
                     "answer": list(after_fixed["answer"]),
                     "verdict": "graded", "reason": None}
            case_verdict, reason = "unconfirmed", "after-not-pass"
        rows.append({"key": key, "suite": key.split("/")[0],
                     "id": key.split("/", 1)[1], "expected": list(expected[key]),
                     "before": before, "after": after,
                     "verdict": case_verdict, "reason": reason})
    evidence = {"schema": learn.EVIDENCE_SCHEMA, "bundle": kind,
                "bundle_digest": bundle_digest, "verdict": verdict, "cases": rows}
    return {"digest": bundle_digest, "provenance": prov, "cases": cases,
            "expected": expected, "tools": tools, "context": context,
            "evidence": evidence}


def spec(clusters, verdict="confirmed"):
    selected, skipped, unmapped = [], [], []
    for cluster in clusters:
        if cluster["priority"] == "observe":
            skipped.append({**cluster, "reason": "observe"})
        elif cluster["kind"] not in learn.KIND_CASES:
            skipped.append({**cluster, "reason": "unmapped-kind"})
            unmapped.append(cluster["kind"])
        else:
            selected.append(cluster)
    models = {cluster["kind"]: model(cluster, verdict) for cluster in selected}
    manifest = {
        "schema": learn.CANDIDATE_MANIFEST_SCHEMA, "clusters": clusters,
        "clusters_digest": digest(clusters),
        "bundles": {
            kind: {"path": kind, "cases": list(learn.KIND_CASES[kind]),
                   "evidence": item["evidence"]["verdict"]}
            for kind, item in models.items()
        },
        "skipped": skipped,
    }
    issues = ["unmapped-cluster:" + kind for kind in unmapped]
    confirmed = bool(models) and not issues and all(
        item["evidence"]["verdict"] == "confirmed" for item in models.values())
    regrade = {
        "schema": learn.REGRADE_SCHEMA,
        "verdict": "confirmed" if confirmed else "unconfirmed",
        "bundles": {kind: clone(item["evidence"])
                    for kind, item in models.items()},
    }
    if issues:
        regrade["issues"] = issues
    return manifest, models, regrade, 0 if confirmed else 1


def write_model(folder, data):
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("provenance", "cases", "expected", "tools", "evidence"):
        write_json(folder / (name + ".json"), data[name])
    for name, text in data["context"].items():
        path = folder / "context" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")


def runner_factory(collected, inner, clusters, *, blueprint=None, calls=None,
                   disk_mutate=None, generate=None, regrade=None,
                   regrade_code=None, write_manifest=None):
    manifest, models, regrade_default, code_default = blueprint or spec(clusters)
    if generate is None:
        generate = manifest
    if regrade is None:
        regrade = regrade_default
    if regrade_code is None:
        regrade_code = code_default

    def run(script, args):
        name = Path(script).name
        if calls is not None:
            calls.append((name, list(args)))
        if name == "collect.py":
            return proc(0, collected)
        if name == "inner.py":
            return proc(0, inner)
        if name == "cluster.py":
            return proc(0, clusters)
        if name == "candidate.py" and args[0] == "generate":
            out = Path(args[args.index("--out") + 1])
            out.mkdir(parents=True, exist_ok=True)
            write_json(out / "manifest.json",
                       manifest if write_manifest is None else write_manifest)
            for kind, data in models.items():
                write_model(out / kind, data)
            if disk_mutate:
                disk_mutate(out)
            return proc(0, generate)
        if name == "candidate.py" and args[0] == "regrade":
            return proc(regrade_code, regrade)
        raise AssertionError("unexpected args")

    return run
