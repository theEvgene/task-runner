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
