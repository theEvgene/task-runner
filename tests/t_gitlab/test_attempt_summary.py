import unittest
from scripts.t_gitlab.attempt_summary import parse_attempt_summary


class AttemptSummaryTests(unittest.TestCase):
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
