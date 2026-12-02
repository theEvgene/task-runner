import unittest
from scripts.t_gitlab.attempt_summary import parse_attempt_summary


class AttemptSummaryTests(unittest.TestCase):
    def test_unnamed_project_and_missing_earlier_attempts(self):
        test = "cart.spec.ts:1:1 › cart"
        result = parse_attempt_summary(f"  ✓ 1 {test} (8ms)\n  1 passed (1s)")
        self.assertEqual(result["evidence"], "observed")
        self.assertEqual(result["tests"][0]["title"], test)
        partial = parse_attempt_summary(f"  ✓ 3 {test} (retry #2) (8ms)\n  1 flaky\n    {test}")
        self.assertEqual(partial["evidence"], "incomplete")
        self.assertEqual(partial["tests"][0]["outcome"], "passed_on_retry")
        conflicting = parse_attempt_summary(f"  ✓ 1 {test} (8ms)\n  1 flaky\n    {test}")
        self.assertEqual(conflicting["evidence"], "incomplete")
        self.assertEqual(conflicting["tests"][0]["outcome"], "unknown")
        interrupted = parse_attempt_summary(f"  ✓ 1 {test} (8ms)\n  1 interrupted\n    b.spec.ts:1:1 › b\n  1 passed")
        self.assertEqual(interrupted["evidence"], "incomplete")
        self.assertEqual(interrupted["totals"]["interrupted"], 1)
        self.assertEqual(interrupted["tests"][1]["outcome"], "interrupted")
        repeated = parse_attempt_summary(f"  ✓ 1 {test} (8ms)\n  2 passed\n  1 passed")
        self.assertEqual(repeated["evidence"], "incomplete")
        for suffix in (" (2s)", " --", " ───", " (retry #1)"):
            title = test + suffix
            retry = parse_attempt_summary(f"  ✘ 1 {title} (8ms)\n  ✓ 2 {title} (retry #1) (9ms)\n  1 flaky\n    {title}")
            self.assertEqual(retry["evidence"], "observed")
            self.assertEqual([item["title"] for item in retry["tests"]], [title])
            passed = parse_attempt_summary(f"1) [app] › cart › checkout\n  ✓ 1 {title} (8ms)\n  1 passed")
            self.assertEqual(passed["evidence"], "observed")
            self.assertEqual([(t["title"], t["outcome"]) for t in passed["tests"]], [(title, "passed")])

    def test_retry_and_failed_summary(self):
        result = parse_attempt_summary('''  1) [desktop] › a.spec.ts › retries
    Retry #1
  2) [mobile] › b.spec.ts › fails
    Retry #1
  1 failed
    [mobile] › b.spec.ts › fails
  1 flaky
    [desktop] › a.spec.ts › retries
  3 passed''')
        self.assertEqual([x['outcome'] for x in result['tests']], ['passed_on_retry', 'all_failed'])
        self.assertEqual(result['tests'][0]['retries_seen'], [1])
        self.assertEqual(result['totals']['passed'], 3)

    def test_partial_remains_unknown(self):
        result = parse_attempt_summary('  1) [desktop] › a.spec.ts › test\n    Retry #1')
        self.assertEqual(result['evidence'], 'incomplete')
        self.assertEqual(result['tests'][0]['outcome'], 'unknown')
    def test_projects_retries_and_footer_only(self):
        result = parse_attempt_summary('''  ✘  1 [alpha] › a.spec.ts:1:1 › same
  ✓  2 [alpha] › a.spec.ts:1:1 › same (retry #1)
  1) [beta] › a.spec.ts:1:1 › same ─────
    Retry #1
  1 failed
    [beta] › a.spec.ts:1:1 › same
  1 flaky
    [alpha] › a.spec.ts:1:1 › same''')
        self.assertEqual(len(result['tests']), 2)
        self.assertEqual(result['tests'][0]['attempts'][1]['attempt'], 1)
        self.assertEqual(parse_attempt_summary('  1 failed')['evidence'], 'incomplete')

    def test_timed_reviewer_report(self):
        alpha = "[alpha] \u203a a.spec.ts:1:1 \u203a displays Retry #2 message"
        beta = alpha.replace("alpha", "beta")
        trace = f"[app] › cart › checkout\n  \u2718  1 {alpha} (35ms)\n  \u2713  2 {alpha} (retry #1) (9ms)\n  \u2713  3 {beta} (8ms)\n  1) {alpha} \u2500\u2500\u2500\u2500\u2500\u2500\u2500\n    Retry #1\n  1 flaky\n    {alpha}\n  1 passed (1.2s)"
        result = parse_attempt_summary(trace)
        self.assertEqual(len(result['tests']), 2)
        self.assertEqual([x['outcome'] for x in result['tests']], ['passed_on_retry', 'passed'])
        self.assertEqual([a['attempt'] for a in result['tests'][0]['attempts']], [0, 1])
        self.assertEqual(result['tests'][1]['retries_seen'], [])
        self.assertEqual(result['evidence'], 'observed')
        self.assertEqual(parse_attempt_summary(f"  1 failed\n    {alpha}")['evidence'], 'incomplete')

    def test_independent_reporter_fixtures(self):
        flaky = "[desktop] › a.spec.js:1:1 › retry succeeds"
        failed = "[desktop] › a.spec.js:2:1 › both fail"
        trace = (f"  ✓ 1 [desktop] › a.spec.js:3:1 › passes (5ms)\n"
                 f"  ✘ 2 {flaky} (5ms)\n  ✓ 3 {flaky} (retry #1) (5ms)\n"
                 f"  ✘ 4 {failed} (5ms)\n  ✘ 5 {failed} (retry #1) (5ms)\n"
                 f"  1 failed\n    {failed} ─────\n  1 flaky\n    {flaky} ───\n  1 passed (1s)")
        summary = parse_attempt_summary(trace)
        self.assertEqual(summary["evidence"], "observed")
        self.assertEqual([t["outcome"] for t in summary["tests"]], ["passed", "passed_on_retry", "all_failed"])
        title = "sample.spec.js:2:43 › checkout [guest] › accepts order"
        for mark in ("ok", "✓"):
            result = parse_attempt_summary(f"  {mark} 1 [desktop] › {title} (5ms)\n  1 passed (1.0s)")
            self.assertEqual(result["evidence"], "observed")
            self.assertEqual([(t["project"], t["title"]) for t in result["tests"]], [("desktop", title)])
        cases = [
            ("\u2713 1 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts (7ms)\n\u2713 2 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts (retry #1) (8ms)\n 2 passed", [("desktop", "cart.spec.ts:1:1 \u203a accepts"), ("desktop", "cart.spec.ts:1:1 \u203a accepts (retry #1)")]),
            ("\u2713 1 [desktop [ci]] \u203a cart.spec.ts:1:1 \u203a accepts (8ms)\n 1 passed", [("desktop [ci]", "cart.spec.ts:1:1 \u203a accepts")]),
            ("\u2713 1 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts (7ms)\nRetry #1\n\u2713 2 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts again (8ms)\n 2 passed", [("desktop", "cart.spec.ts:1:1 \u203a accepts"), ("desktop", "cart.spec.ts:1:1 \u203a accepts again")]),
            ("1) [app] \u203a cart \u203a checkout\n\u2713 1 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts (8ms)", [("desktop", "cart.spec.ts:1:1 \u203a accepts")]),
            ("  -  1 [desktop] \u203a cart.spec.ts:1:1 \u203a accepts\n  1 skipped", [("desktop", "cart.spec.ts:1:1 \u203a accepts")]),
        ]
        for trace, expected in cases:
            with self.subTest(trace=trace):
                result = parse_attempt_summary(trace)
                self.assertEqual([(t["project"], t["title"]) for t in result["tests"]], expected)
                self.assertTrue(all(not t["retries_seen"] for t in result["tests"]))
        self.assertEqual(parse_attempt_summary(cases[-1][0])["tests"][0]["outcome"], "skipped")

    def test_literal_retry_title_next_to_failed_test_at_same_location(self):
        test = "[desktop] › collision.spec.js:2:58 › checkout"
        result = parse_attempt_summary(f"  x 1 {test} (5ms)\n  ok 2 {test} (retry #1) (5ms)\n"
                                       f"  1 failed\n    {test} ─────\n  1 passed (1s)")
        self.assertEqual(result["evidence"], "observed")
        self.assertEqual([(t["title"], t["outcome"], t["attempts"]) for t in result["tests"]], [
            ("collision.spec.js:2:58 › checkout", "all_failed", [{"attempt": 0, "status": "failed"}]),
            ("collision.spec.js:2:58 › checkout (retry #1)", "passed", [{"attempt": 0, "status": "passed"}]),
        ])
        result = parse_attempt_summary(f"  x 1 {test} (5ms)\n  ok 2 {test} (retry #1) (5ms)\n"
                                       f"  ok 3 {test} (retry #1) (2ms)\n  1 flaky\n    {test} ─────\n  1 passed (1s)")
        self.assertEqual(result["evidence"], "observed")
        self.assertEqual([(t["outcome"], [a["attempt"] for a in t["attempts"]]) for t in result["tests"]],
                         [("passed_on_retry", [0, 1]), ("passed", [0])])
        literal = test + " (retry #1)"
        for repeated in (False, True):
            retries = f"  x 3 {literal} (5ms)\n  x 4 {literal} (retry #1) (5ms)\n" if repeated else ""
            result = parse_attempt_summary(f"  x 1 {test} (5ms)\n  x 2 {literal} (5ms)\n{retries}"
                                           f"  2 failed\n    {test} ─────\n    {literal} ─────")
            self.assertEqual(result["evidence"], "observed")
            attempts = [0, 1] if repeated else [0]
            self.assertEqual([[a["attempt"] for a in t["attempts"]] for t in result["tests"]], [attempts, attempts])

    def test_passing_serial_member_runs_again_with_the_group(self):
        first = "[desktop] › serial.spec.js:3:1 › always passes"
        second = "[desktop] › serial.spec.js:4:1 › recovers"
        result = parse_attempt_summary(
            f"Running 2 tests using 1 worker\n  ok 1 {first} (3ms)\n  x 2 {second} (8ms)\n"
            f"  ok 3 {first} (retry #1) (3ms)\n  ok 4 {second} (retry #1) (5ms)\n"
            f"  1 flaky\n    {second} ─────\n  1 passed (1s)")
        self.assertEqual(result["evidence"], "observed")
        self.assertEqual([(t["outcome"], [a["status"] for a in t["attempts"]]) for t in result["tests"]],
                         [("passed", ["passed", "passed"]), ("passed_on_retry", ["failed", "passed"])])

    def test_flaky_serial_member_remains_flaky_after_another_group_retry(self):
        first = "[desktop] › serial.spec.js:3:1 › first"
        second = "[desktop] › serial.spec.js:4:1 › second"
        result = parse_attempt_summary(
            f"Running 2 tests using 1 worker\n  x 1 {first}\n  - 2 {second}\n"
            f"  ok 3 {first} (retry #1)\n  x 4 {second} (retry #1)\n"
            f"  ok 5 {first} (retry #2)\n  ok 6 {second} (retry #2)\n"
            f"  2 flaky\n    {first} ─────\n    {second} ─────")
        self.assertEqual(result["evidence"], "observed")
        self.assertEqual([t["outcome"] for t in result["tests"]], ["passed_on_retry", "passed_on_retry"])
        self.assertEqual([[(a["attempt"], a["status"]) for a in t["attempts"]] for t in result["tests"]],
                         [[(0, "failed"), (1, "passed"), (2, "passed")],
                          [(0, "skipped"), (1, "failed"), (2, "passed")]])
