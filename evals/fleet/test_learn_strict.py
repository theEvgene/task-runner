import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import learn
import replay
from learn_saved import saved_answers, trusted_diagnostics
from learn_test_support import (
    SENTINEL, clone, digest, edit_json, event, fleet_dir, runner_factory, spec,
    tamper_bundle, write_json,
)


def real_model(cluster):
    kind = cluster["kind"]
    fixtures = {suite: replay.paired_cases(suite) for suite in ("argv", "holdout")}
    saved = saved_answers()
    before_ctx = replay.historical(argv=True, version="ec16e68b")
    after_ctx = replay.historical(argv=True, version="0f7298d4")
    cases, expected, tools, prov_rows = [], {}, {}, []
    for key in learn.KIND_CASES[kind]:
        suite, case_id = key.split("/", 1)
        row = next(row for row in fixtures[suite] if row[0] == case_id)
        cases.append({"key": key, "suite": suite, "id": case_id,
                      "source": row[1], "request": row[2]})
        expected[key] = list(row[4])
        tools[key] = {"help": row[3]}
        prov_rows.append({"key": key, "suite": suite, "id": case_id,
                          "source": row[1], "fixture": suite + ".json",
                          "fixture_digest": digest(fixtures[suite])})
    prov = {
        "schema": learn.PROVENANCE_SCHEMA, "cluster": dict(cluster),
        "cases": prov_rows,
        "archived_context": {
            "root": "evals/fleet/archive", "version": "0f7298d4",
            "before_version": "ec16e68b",
            "files": {name: digest(text) for name, text in after_ctx.items()},
            "before_files": {name: digest(text) for name, text in before_ctx.items()},
        },
        "saved_evidence": {
            "argv": {"before": "argv-before.json", "after": "argv-after.json"},
            "holdout": {"before": "holdout-before.json", "after": "holdout-after.json"},
        },
    }
    bundle_digest = digest({"provenance": prov, "cases": cases,
                            "expected": expected, "tools": tools,
                            "context": after_ctx})
    rows = []
    for key in learn.KIND_CASES[kind]:
        suite, case_id = key.split("/", 1)
        b = saved[(suite, "before")][case_id]
        a = saved[(suite, "after")][case_id]
        bd = trusted_diagnostics(kind, suite, case_id, "before")
        ad = trusted_diagnostics(kind, suite, case_id, "after")
        before = {"saved_status": b["status"], "regraded": b["status"],
                  "answer": list(b["answer"]), "verdict": "graded",
                  "reason": None, "unexpected_flags": bd["unexpected_flags"],
                  "missing_flags": bd["missing_flags"]}
        after = {"saved_status": a["status"], "regraded": a["status"],
                 "answer": list(a["answer"]), "verdict": "graded",
                 "reason": None, "unexpected_flags": ad["unexpected_flags"],
                 "missing_flags": ad["missing_flags"]}
        rows.append({"key": key, "suite": suite, "id": case_id,
                     "expected": list(expected[key]), "before": before,
                     "after": after, "verdict": "confirmed", "reason": None})
    evidence = {"schema": learn.EVIDENCE_SCHEMA, "bundle": kind,
                "bundle_digest": bundle_digest, "verdict": "confirmed",
                "cases": rows}
    return {"digest": bundle_digest, "provenance": prov, "cases": cases,
            "expected": expected, "tools": tools, "context": after_ctx,
            "evidence": evidence}


def real_spec(clusters):
    models = {cluster["kind"]: real_model(cluster) for cluster in clusters}
    manifest = {
        "schema": learn.CANDIDATE_MANIFEST_SCHEMA,
        "clusters": [dict(cluster) for cluster in clusters],
        "clusters_digest": digest(clusters),
        "bundles": {
            kind: {"path": kind, "cases": list(learn.KIND_CASES[kind]),
                   "evidence": "confirmed"}
            for kind in models},
        "skipped": [],
    }
    regrade = {"schema": learn.REGRADE_SCHEMA, "verdict": "confirmed",
               "bundles": {kind: clone(data["evidence"])
                           for kind, data in models.items()}}
    return manifest, models, regrade, 0


class LearnStrictTests(unittest.TestCase):
    def inputs(self, folder):
        path = folder / "in.jsonl"
        path.write_text('{"raw": "' + SENTINEL + '"}\n', encoding="utf-8")
        return [str(path)]

    def execute(self, root, runner):
        fleet = fleet_dir(root / "fleet")
        out = root / "run"
        inputs = self.inputs(root)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(learn, "SCRIPT_DIR", fleet), \
                patch.object(learn, "run_command", runner), \
                contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            code = learn.main([*inputs, "--out", str(out)])
        return code, out, stdout.getvalue(), stderr.getvalue()

    def assert_generate_failed(self, code, out, stdout, stderr):
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("stage generate failed", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn(SENTINEL, stderr)
        self.assertFalse((out / "report.json").exists())
        self.assertFalse((out / "regrade.json").exists())

    def test_cluster_rejects_boolean_and_float_sessions(self):
        for bad in (True, 1.0):
            with self.subTest(sessions=bad), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                clusters = [{"kind": "jira-compact", "sessions": bad,
                             "priority": "candidate"}]
                runner = runner_factory([event(1)], [], clusters,
                                        blueprint=spec([]))
                code, out, stdout, stderr = self.execute(root, runner)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertIn("stage cluster failed", stderr)
                self.assertFalse((out / "report.json").exists())

    def test_manifest_sessions_reject_bool_and_float_on_stdout_and_disk(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 1, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "observe"},
        ]
        blueprint = spec(clusters)
        rows = {
            "cluster": lambda m, bad: m["clusters"][0].update(sessions=bad),
            "skipped": lambda m, bad: m["skipped"][0].update(sessions=bad),
        }
        for where in ("stdout", "disk"):
            for row, change in rows.items():
                for bad in (True, 1.0):
                    label = f"{where}-{row}-{bad!r}"
                    with self.subTest(label=label), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        calls = []
                        if where == "stdout":
                            bad_manifest = clone(blueprint[0])
                            change(bad_manifest, bad)
                            runner = runner_factory(
                                [event(1)], [], clusters, blueprint=blueprint,
                                generate=bad_manifest,
                                write_manifest=blueprint[0], calls=calls)
                        else:
                            def mutate_disk(out, change=change, bad=bad):
                                edit_json(out / "manifest.json",
                                          lambda m: change(m, bad))
                            runner = runner_factory(
                                [event(1)], [], clusters, blueprint=blueprint,
                                disk_mutate=mutate_disk, calls=calls)
                        code, out, stdout, stderr = self.execute(root, runner)
                        self.assert_generate_failed(code, out, stdout, stderr)
                        self.assertFalse(any(
                            name == "candidate.py" and args[0] == "regrade"
                            for name, args in calls))

    def test_provenance_cluster_sessions_reject_bool_and_float(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        for bad in (True, 1.0):
            with self.subTest(sessions=bad), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def mutate(out, bad=bad):
                    folder = out / "jira-compact"
                    prov = json.loads((folder / "provenance.json").read_text(
                        encoding="utf-8"))
                    prov["cluster"]["sessions"] = bad
                    write_json(folder / "provenance.json", prov)
                    cases = json.loads((folder / "cases.json").read_text(
                        encoding="utf-8"))
                    expected = json.loads((folder / "expected.json").read_text(
                        encoding="utf-8"))
                    tools = json.loads((folder / "tools.json").read_text(
                        encoding="utf-8"))
                    context = {
                        name: (folder / "context" / name).read_text(
                            encoding="utf-8").removesuffix("\n")
                        for name in prov["archived_context"]["files"]
                    }
                    bundle_digest = digest({
                        "provenance": prov, "cases": cases,
                        "expected": expected, "tools": tools,
                        "context": context,
                    })
                    edit_json(folder / "evidence.json",
                              lambda e: e.update(bundle_digest=bundle_digest))

                runner = runner_factory([event(1)], [], clusters,
                                        disk_mutate=mutate)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_generate_failed(code, out, stdout, stderr)

    def test_context_rejects_invalid_and_drive_relative_paths(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        names = (
            "C:foo", "C:/foo", "C:\\foo", "/foo", "//server/share/x",
            "\\\\server\\share\\x", "../foo", "a/../b", "./foo", "a//b", "a/",
        )
        for name in names:
            with self.subTest(path=name), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)

                def mutate(out, name=name):
                    edit_json(
                        out / "jira-compact/provenance.json",
                        lambda p: p["archived_context"].update(
                            files={name: "0" * 64}))

                runner = runner_factory([event(1)], [], clusters,
                                        disk_mutate=mutate)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_generate_failed(code, out, stdout, stderr)

    def test_before_files_rejects_invalid_paths_with_recomputed_digest(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        for name in ("C:foo", "C:/foo", "/foo", "../foo"):
            with self.subTest(path=name), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                blueprint = spec(clusters)
                data = blueprint[1]["jira-compact"]
                bad_prov = clone(data["provenance"])
                bad_prov["archived_context"]["before_files"] = {name: "0" * 64}
                new_digest = digest({
                    "provenance": bad_prov, "cases": data["cases"],
                    "expected": data["expected"], "tools": data["tools"],
                    "context": data["context"],
                })
                bad_regrade = clone(blueprint[2])
                bad_regrade["bundles"]["jira-compact"][
                    "bundle_digest"] = new_digest

                def mutate(out, prov=bad_prov, value=new_digest):
                    write_json(out / "jira-compact/provenance.json", prov)
                    edit_json(out / "jira-compact/evidence.json",
                              lambda e: e.update(bundle_digest=value))

                runner = runner_factory(
                    [event(1)], [], clusters, blueprint=blueprint,
                    regrade=bad_regrade, disk_mutate=mutate)
                code, out, stdout, stderr = self.execute(root, runner)
                self.assert_generate_failed(code, out, stdout, stderr)

    def test_confirmed_answers_reject_null_private_even_if_results_agree(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        bad_values = (None, [], ["t-lan", "run", "--x"], [SENTINEL])
        for arm in ("before", "after"):
            for bad in bad_values:
                with self.subTest(arm=arm, answer=bad), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    manifest, models, regrade, code = spec(clusters)
                    for kind, data in models.items():
                        for row in data["evidence"]["cases"]:
                            row[arm]["answer"] = clone(bad)
                        for row in regrade["bundles"][kind]["cases"]:
                            row[arm]["answer"] = clone(bad)
                    runner = runner_factory(
                        [event(1)], [], clusters,
                        blueprint=(manifest, models, regrade, code))
                    code, out, stdout, stderr = self.execute(root, runner)
                    self.assert_generate_failed(code, out, stdout, stderr)

    def test_confirmed_diagnostics_reject_private_flags_when_docs_agree(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "required"},
        ]
        base = real_spec(clusters)
        cases = (
            ("synthetic", [f"--token={SENTINEL}"]),
            ("wrong-valid", ["--bogus"]),
            ("missing-key", None),
        )
        for kind in ("jira-compact", "lan-timeout"):
            for arm in ("before", "after"):
                for field in ("unexpected_flags", "missing_flags"):
                    for label, value in cases:
                        with self.subTest(kind=kind, arm=arm, field=field,
                                          bad=label), \
                                tempfile.TemporaryDirectory() as tmp:
                            manifest, models, regrade, code = clone(base)
                            for row in models[kind]["evidence"]["cases"]:
                                if value is None:
                                    row[arm].pop(field)
                                else:
                                    row[arm][field] = clone(value)
                            for row in regrade["bundles"][kind]["cases"]:
                                if value is None:
                                    row[arm].pop(field)
                                else:
                                    row[arm][field] = clone(value)
                            runner = runner_factory(
                                [event(1)], [], clusters,
                                blueprint=(manifest, models, regrade, code))
                            code, out, stdout, stderr = self.execute(
                                Path(tmp), runner)
                            self.assert_generate_failed(
                                code, out, stdout, stderr)

    def test_unconfirmed_arm_answer_and_diagnostics_bind_canonical(self):
        clusters = [{"kind": "jira-compact", "sessions": 1,
                     "priority": "candidate"}]
        base = spec(clusters, verdict="unconfirmed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = runner_factory([event(1)], [], clusters, blueprint=base)
            code, out, stdout, stderr = self.execute(root, runner)
            self.assertEqual(code, 1)
            self.assertEqual(stderr, "")
            self.assertEqual(json.loads(stdout)["verdict"], "unconfirmed")
        mutations = (
            ("after", "answer", [f"--token={SENTINEL}"]),
            ("after", "answer", ["t-jira", "read-fields", "--issue", "X"]),
            ("before", "unexpected_flags", [f"--token={SENTINEL}"]),
            ("before", "missing_flags", ["--bogus"]),
        )
        for arm, field, value in mutations:
            with self.subTest(arm=arm, field=field), \
                    tempfile.TemporaryDirectory() as tmp:
                manifest, models, regrade, code = clone(base)
                for row in models["jira-compact"]["evidence"]["cases"]:
                    row[arm][field] = clone(value)
                for row in regrade["bundles"]["jira-compact"]["cases"]:
                    row[arm][field] = clone(value)
                runner = runner_factory(
                    [event(1)], [], clusters,
                    blueprint=(manifest, models, regrade, code))
                code, out, stdout, stderr = self.execute(Path(tmp), runner)
                self.assert_generate_failed(code, out, stdout, stderr)

    def test_canonical_bundle_rejects_tampered_fields_with_new_digest(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 1, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "required"},
        ]
        for tag in ("expected", "cases", "provenance", "tools", "context"):
            for kind in ("jira-compact", "lan-timeout"):
                with self.subTest(tag=tag, kind=kind), \
                        tempfile.TemporaryDirectory() as tmp:
                    manifest, models, regrade, code = clone(real_spec(clusters))

                    def mutate(out, tag=tag, kind=kind, regrade=regrade):
                        tamper_bundle(out, kind, regrade, tag)

                    runner = runner_factory(
                        [event(1)], [], clusters,
                        blueprint=(manifest, models, regrade, code),
                        disk_mutate=mutate)
                    code, out, stdout, stderr = self.execute(Path(tmp), runner)
                    self.assert_generate_failed(code, out, stdout, stderr)

    def test_actual_fixtures_confirm_and_summary_omits_raw_answers(self):
        clusters = [
            {"kind": "jira-compact", "sessions": 2, "priority": "candidate"},
            {"kind": "lan-timeout", "sessions": 1, "priority": "required"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blueprint = real_spec(clusters)
            runner = runner_factory([event(1)], [], clusters,
                                    blueprint=blueprint)
            code, out, stdout, stderr = self.execute(root, runner)
            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            report = json.loads(stdout)
            self.assertEqual(report["verdict"], "confirmed")
            summary = (out / "report.json").read_text(encoding="utf-8")
            for token in ("answer", "read-fields", "return-file", "t-jira", "t-lan"):
                self.assertNotIn(token, stdout)
                self.assertNotIn(token, summary)
            regrade = json.loads((out / "regrade.json").read_text(encoding="utf-8"))
            saved = saved_answers()
            for result in regrade["bundles"].values():
                for case in result["cases"]:
                    for arm in ("before", "after"):
                        self.assertEqual(
                            case[arm]["answer"],
                            saved[(case["suite"], arm)][case["id"]]["answer"])
                        self.assertEqual(
                            case[arm]["unexpected_flags"],
                            trusted_diagnostics(
                                result["bundle"], case["suite"], case["id"],
                                arm)["unexpected_flags"])
                        self.assertEqual(
                            case[arm]["missing_flags"],
                            trusted_diagnostics(
                                result["bundle"], case["suite"], case["id"],
                                arm)["missing_flags"])
            self.assertNotIn(SENTINEL, json.dumps(regrade))


if __name__ == "__main__":
    unittest.main()
