import json
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts' / 'dell_lan'))
import branch_operation as operation


class LegacyEvidenceTest(unittest.TestCase):
    def test_request_evidence(self):
        intent = {'branch': 'topic', 'commit': 'abc', 'target_branch': 'main', 'host': 'host', 'project': 'team/project'}
        request = {'branch': 'topic', 'expectedCommit': 'abc', 'targetBranch': 'main', 'host': 'host', 'project': 'team/project'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'request.json'
            record = {'request': str(path)}
            self.assertEqual(operation._legacy_request_matches(record, intent), 'unknown')
            path.write_text('{', encoding='utf8')
            self.assertEqual(operation._legacy_request_matches(record, intent), 'unknown')
            path.write_text(json.dumps({'branch': 'topic'}), encoding='utf8')
            self.assertEqual(operation._legacy_request_matches(record, intent), 'unknown')
            path.write_text(json.dumps(request), encoding='utf8')
            record['requestSha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(operation._legacy_request_matches(record, intent), 'match')
            for key in ('project', 'expectedCommit', 'branch'):
                with self.subTest(key=key):
                    path.write_text(json.dumps({**request, key: 'different'}), encoding='utf8')
                    self.assertEqual(operation._legacy_request_matches(record, intent), 'unknown')
                    record['requestSha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
                    self.assertEqual(operation._legacy_request_matches(record, intent), 'different')
                    operation.write_record(Path(tmp) / 'branch-operation-old.json', {'schema': operation.OPERATION_SCHEMA, 'jobId': 'old', **record})
                    self.assertIsNone(operation._adopt_legacy(Path(tmp), Path(tmp) / 'branch-operation-new.json', intent))

    def test_explicit_operation_preserves_the_bound_bridge_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {'receipt_dir': tmp, 'operation_id': 'one', 'bridge_dir': 'old'}
            with operation.locked(config) as (path, digest, _):
                operation.write_record(path, {'binding': digest, 'intent': operation.intent_of(config), 'jobId': 'old'})
            with self.assertRaises(operation.Stop):
                with operation.locked(dict(config, bridge_dir='different')):
                    self.fail('adopted a changed intent')

    def test_ambiguous_candidates_block_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            intent = {'branch': 'topic'}
            for job in ('one', 'two'):
                operation.write_record(directory / f'branch-operation-{job}.json', {'schema': operation.OPERATION_SCHEMA, 'jobId': job, 'intent': intent})
            with self.assertRaises(operation.Stop) as caught:
                operation._adopt_legacy(directory, directory / 'branch-operation-new.json', intent)
            self.assertEqual({c['jobId'] for c in caught.exception.candidates}, {'one', 'two'})
            self.assertFalse((directory / 'branch-operation-new.json').exists())


if __name__ == '__main__':
    unittest.main()
