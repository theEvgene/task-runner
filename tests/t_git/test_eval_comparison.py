"""Regression tests for eval baseline comparison over scenario identity.

Issue #185: comparing whole-run aggregates from unlike scenario sets reported
regressions that never happened (an older four-scenario baseline against a ten
scenario run). These tests pin the reproduction, the common-ID comparison, the
coverage report, the unavailable-versus-zero distinction, the legacy
aggregate-only baseline, and recovery evidence.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from t_git import eval_comparison as comparison
from t_git.evals import run_evals

BASE_SCENARIOS = ("compare_exact", "compare_divergent_blocks",
                  "deps_plan_no_calls", "recovery_unauthorized_push_refused")


def _baseline_file(root: Path, record) -> Path:
    path = root / "prior.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _legacy_verdict(record: dict, metrics: dict) -> str | None:
    """The pre-fix aggregate rule, kept here only to prove the reproduction."""
    base_rate, base_calls = float(record["successRate"]), int(record["calls"])
    if metrics["successRate"] < base_rate:
        return "success-rate-dropped"
    if int(metrics["calls"]) > base_calls:
        return "call-count-increased"
    return None


class BaselineComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_false_regression_from_unlike_sets_is_prevented(self) -> None:
        """4 old vs 10 new scenario IDs: same journeys, one added failure."""
        old = {"schema": "t-git-eval/1", "scenarios": 4, "succeeded": 4,
               "calls": 12, "successRate": 1.0,
               "results": [{"name": name, "ok": True, "calls": 3}
                           for name in BASE_SCENARIOS]}
        new_results = [{"name": name, "ok": True, "calls": 3}
                       for name in BASE_SCENARIOS]
        new_results += [{"name": f"pair_{index}", "ok": True, "calls": 5}
                        for index in range(4)]
        new_results += [{"name": "completion_recovery_github", "ok": False,
                         "calls": 6},
                        {"name": "completion_recovery_gitlab", "ok": True,
                         "calls": 6}]
        new_metrics = {"successRate": 0.9, "calls": sum(row["calls"]
                                                        for row in new_results)}
        record = json.loads(_baseline_file(self.root, old).read_text("utf-8"))

        # The replaced aggregate rule flags two regressions over unlike sets.
        self.assertEqual(_legacy_verdict(record, new_metrics),
                         "success-rate-dropped")
        self.assertGreater(new_metrics["calls"], int(record["calls"]))

        compared = comparison.compare(new_results, new_metrics,
                                      comparison.load_baseline(
                                          self.root / "prior.json"))
        block = compared["baseline"]
        self.assertIsNone(compared["regression"])
        self.assertEqual(block["mode"], "scenarios")
        self.assertEqual(block["coverage"]["covered"], 4)
        self.assertEqual(block["coverage"]["baseline"], 4)
        self.assertEqual(block["coverage"]["current"], 10)
        self.assertEqual(block["coverage"]["baselineOnly"], [])
        self.assertEqual(len(block["coverage"]["currentOnly"]), 6)
        self.assertTrue(block["covered"]["available"])
        self.assertEqual(block["covered"]["delta"]["successRate"], 0.0)
        self.assertEqual(block["covered"]["delta"]["calls"], 0)
        self.assertFalse(any(item["regressed"] for item in block["scenarios"]))
        # Whole-run aggregates stay informational, never the verdict.
        self.assertTrue(block["informational"])
        self.assertTrue(block["aggregates"]["informational"])
        self.assertEqual(block["aggregates"]["current"]["successRate"], 0.9)

    def test_true_scenario_regression_is_reported(self) -> None:
        old = {"schema": "t-git-eval/1", "successRate": 1.0, "calls": 4,
               "results": [{"name": "compare_exact", "ok": True, "calls": 2},
                           {"name": "compare_divergent_blocks", "ok": True,
                            "calls": 2}]}
        current = [{"name": "compare_exact", "ok": False, "calls": 3},
                   {"name": "compare_divergent_blocks", "ok": True, "calls": 2}]
        metrics = {"successRate": 0.5, "calls": 5}
        compared = comparison.compare(
            current, metrics,
            comparison.load_baseline(_baseline_file(self.root, old)))
        self.assertEqual(compared["regression"], "success-rate-dropped")
        block = compared["baseline"]
        self.assertEqual(block["coverage"]["covered"], 2)
        by_name = {item["name"]: item for item in block["scenarios"]}
        self.assertTrue(by_name["compare_exact"]["regressed"])
        self.assertIn("success-dropped", by_name["compare_exact"]["reasons"])
        self.assertIn("calls-increased", by_name["compare_exact"]["reasons"])
        self.assertFalse(by_name["compare_divergent_blocks"]["regressed"])

    def test_unavailable_field_is_not_an_observed_zero(self) -> None:
        old = {"schema": "t-git-eval/1", "successRate": 1.0, "calls": 1,
               "results": [{"name": "completion_recovery_github", "ok": True,
                            "calls": 1}]}
        current = [{"name": "completion_recovery_github", "ok": True,
                    "calls": 1, "manualInputs": 0}]
        compared = comparison.compare(
            current, {"successRate": 1.0, "calls": 1},
            comparison.load_baseline(_baseline_file(self.root, old)))
        fields = compared["baseline"]["scenarios"][0]["fields"]
        self.assertFalse(fields["manualInputs"]["available"])
        self.assertIsNone(fields["manualInputs"]["baseline"])
        self.assertIsNone(fields["manualInputs"]["delta"])
        self.assertEqual(fields["manualInputs"]["current"], 0)
        self.assertIsNone(compared["regression"])

        # An explicit zero on both sides is evidence, and reports a zero delta.
        old["results"][0]["manualInputs"] = 0
        compared = comparison.compare(
            current, {"successRate": 1.0, "calls": 1},
            comparison.load_baseline(_baseline_file(self.root, old)))
        fields = compared["baseline"]["scenarios"][0]["fields"]
        self.assertTrue(fields["manualInputs"]["available"])
        self.assertEqual(fields["manualInputs"]["baseline"], 0)
        self.assertEqual(fields["manualInputs"]["delta"], 0)

    def test_manual_input_increase_is_a_real_regression(self) -> None:
        old = {"schema": "t-git-eval/1", "successRate": 1.0, "calls": 1,
               "results": [{"name": "completion_recovery_gitlab", "ok": True,
                            "calls": 1, "manualInputs": 1},
                           {"name": "compare_exact", "ok": True, "calls": 7}]}
        current = [{"name": "completion_recovery_gitlab", "ok": True,
                    "calls": 1, "manualInputs": 2},
                   {"name": "compare_exact", "ok": True, "calls": 7}]
        compared = comparison.compare(
            current, {"successRate": 1.0, "calls": 1},
            comparison.load_baseline(_baseline_file(self.root, old)))
        self.assertEqual(compared["regression"], "manual-inputs-increased")

    def test_cli_call_increase_and_recovery_drop_have_distinct_verdicts(self) -> None:
        old = {"schema": "t-git-eval/1", "successRate": 1.0, "calls": 1,
               "results": [{"name": "pair_recovery", "ok": True, "calls": 1,
                            "cliCalls": 2, "recovered": True}]}
        baseline = comparison.load_baseline(_baseline_file(self.root, old))
        for cli_calls, recovered, expected in (
            (3, True, "cli-calls-increased"),
            (2, False, "recovery-dropped"),
            (3, False, "cli-calls-increased"),
        ):
            with self.subTest(cli_calls=cli_calls, recovered=recovered):
                current = [{"name": "pair_recovery", "ok": True, "calls": 1,
                            "cliCalls": cli_calls, "recovered": recovered}]
                compared = comparison.compare(
                    current, {"successRate": 1.0, "calls": 1}, baseline)
                self.assertEqual(compared["regression"], expected)

    def test_legacy_aggregate_only_baseline_is_unavailable_not_proof(self) -> None:
        old = {"schema": "t-git-eval/1", "scenarios": 4, "succeeded": 4,
               "calls": 12, "successRate": 1.0, "recovery": True}
        current = [{"name": "compare_exact", "ok": True, "calls": 40}]
        compared = comparison.compare(
            current, {"successRate": 1.0, "calls": 40},
            comparison.load_baseline(_baseline_file(self.root, old)))
        block = compared["baseline"]
        self.assertEqual(block["mode"], "aggregate-only")
        self.assertIsNone(compared["regression"])
        self.assertEqual(block["covered"]["reason"],
                         "baseline-without-scenario-ids")
        self.assertFalse(block["covered"]["available"])
        self.assertIsNone(block["coverage"]["covered"])
        self.assertIsNone(block["coverage"]["baselineOnly"])
        self.assertIsNone(block["coverage"]["currentOnly"])
        # Aggregates survive as reported context, not as a verdict.
        self.assertEqual(block["successRate"], 1.0)
        self.assertEqual(block["calls"], 12)
        self.assertTrue(block["informational"])

    def test_jsonl_payload_and_unreadable_baselines(self) -> None:
        rows = [{"name": "compare_exact", "ok": False, "calls": 9}]
        jsonl = self.root / "metrics.jsonl"
        jsonl.write_text("\n".join(json.dumps(record) for record in (
            {"schema": "t-git-eval/1", "successRate": 1.0, "calls": 12},
            {"schema": "t-git-eval/1", "successRate": 0.5, "calls": 9,
             "results": rows},
        )) + "\n", encoding="utf-8")
        loaded = comparison.load_baseline(jsonl)
        self.assertEqual(loaded["mode"], "scenarios")
        self.assertEqual(loaded["successRate"], 0.5)
        self.assertEqual([row["name"] for row in loaded["results"]],
                         ["compare_exact"])

        payload = self.root / "payload.json"
        payload.write_text(json.dumps({
            "schema": "t-git/1", "command": "eval",
            "scenarios": [{"name": "compare_exact", "ok": True, "calls": 2}],
            "metrics": {"successRate": 1.0, "calls": 2}}), encoding="utf-8")
        loaded = comparison.load_baseline(payload)
        self.assertEqual(loaded["mode"], "scenarios")
        self.assertEqual(loaded["calls"], 2)

        self.assertEqual(comparison.load_baseline(self.root / "missing.json")
                         ["mode"], "unreadable")
        broken = self.root / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        self.assertEqual(comparison.load_baseline(broken)["mode"], "unreadable")
        self.assertEqual(comparison.load_baseline(None)["mode"], "none")

    def test_recovery_uses_explicit_evidence_only(self) -> None:
        # A passing refusal whose name mentions recovery proves no recovery.
        scenarios = [{"name": "recovery_unauthorized_push_refused", "ok": True,
                      "calls": 1},
                     {"name": "pair_equivalent_refusal_github", "ok": True,
                      "recovered": None},
                     {"name": "pair_recovery_github", "ok": True,
                      "recovered": True}]
        value, evidence = comparison.recovery_summary(scenarios)
        self.assertIs(value, True)
        self.assertEqual(evidence, {"observed": 1, "recovered": 1, "rate": 1.0})

        scenarios.append({"name": "completion_recovery_gitlab", "ok": True,
                          "recovered": False})
        value, evidence = comparison.recovery_summary(scenarios)
        self.assertIs(value, False)
        self.assertEqual(evidence["observed"], 2)
        self.assertEqual(evidence["recovered"], 1)

        value, evidence = comparison.recovery_summary(
            [{"name": "recovery_unauthorized_push_refused", "ok": True}])
        self.assertIsNone(value)
        self.assertEqual(evidence["observed"], 0)
        self.assertIsNone(evidence["rate"])

    def test_real_eval_persists_results_and_compares_common_ids(self) -> None:
        metrics_out = self.root / "metrics.jsonl"
        payload, code = run_evals(metrics_out=str(metrics_out))
        self.assertEqual(code, 0, payload)
        metrics = payload["metrics"]
        self.assertEqual(metrics["scenarios"], len(payload["scenarios"]))
        self.assertEqual(len(metrics["results"]), len(payload["scenarios"]))
        self.assertIsNotNone(metrics["recovery"])
        self.assertEqual(metrics["recoveryEvidence"]["observed"],
                         sum(isinstance(row.get("recovered"), bool)
                             for row in payload["scenarios"]))
        names = [row["name"] for row in metrics["results"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(set(BASE_SCENARIOS).issubset(names))

        # A legacy baseline written before pair/completion journeys existed.
        legacy = {key: metrics[key] for key in
                  ("schema", "calls", "successRate", "succeeded", "scenarios")}
        legacy["scenarios"] = 4
        legacy["succeeded"] = 4
        legacy["calls"] = sum(row["calls"] for row in metrics["results"]
                              if row["name"] in BASE_SCENARIOS)
        legacy["results"] = [row for row in metrics["results"]
                             if row["name"] in BASE_SCENARIOS]
        legacy_path = _baseline_file(self.root, legacy)
        compared = comparison.compare(payload["scenarios"], metrics,
                                      comparison.load_baseline(legacy_path))
        block = compared["baseline"]
        self.assertIsNone(compared["regression"])
        self.assertEqual(block["coverage"]["covered"], 4)
        self.assertEqual(set(block["coverage"]["currentOnly"]),
                         set(names) - set(BASE_SCENARIOS))
        self.assertTrue(all(item["fields"]["ok"]["available"]
                            for item in block["scenarios"]))


if __name__ == "__main__":
    unittest.main()
