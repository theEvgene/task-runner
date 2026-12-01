import io, json, sys, tempfile, unittest
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from t_gitlab.cli import main
from t_gitlab.chunks import write_chunks
from t_gitlab.ci_retry import reconcile_job_retry
from t_gitlab.state import StateStore

URL = 'https://gitlab.example.com/a/b/-/merge_requests/1'

class CorrectionTests(unittest.TestCase):
    def call(self, args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(args, **kwargs)
        return code, out.getvalue(), json.loads(out.getvalue())

    def test_wire_chunk_and_large_validated_body(self):
        with tempfile.TemporaryDirectory() as d:
            data = [{'id': i, 'notes': [{'id': i, 'body': 'ok', 'author': {'username': 'alice'}}]} for i in range(500)]
            result = write_chunks(kind='discussions', payload=data, chunk_dir=d)
            code, wire, payload = self.call(['read-chunk', '--handle', result['handle'], '--chunk', '1', '--chunk-dir', d, '--log-file', 'NUL'])
            self.assertEqual(code, 0)
            self.assertLessEqual(len(wire.encode('ascii')), 16000)
            body = 'x' * 300000
            code, wire, result = self.call(['validate', '--target-command', 'reply', '--url', URL, '--discussion-id', 'd', '--body', body, '--state-dir', d, '--log-file', 'NUL'])
            self.assertEqual(code, 0)
            self.assertLess(len(wire.encode('ascii')), 16000)
            path = result['next_actions'][0]['args']['body_file']
            self.assertEqual(Path(path).read_text(encoding='utf-8'), body)
            self.assertIn('--body-file', result['next_actions'][0]['command'])

    def test_materialization_failure_is_json(self):
        with tempfile.TemporaryDirectory() as d, patch('t_gitlab.validate._materialize_validated_text', side_effect=OSError('denied')):
            code, _, result = self.call(['validate', '--target-command', 'reply', '--url', URL, '--discussion-id', 'd', '--body', 'x' * 100, '--state-dir', d, '--log-file', 'NUL'])
            self.assertNotEqual(code, 0)
            self.assertEqual(result['error']['code'], 'file_write_error')

    @unittest.skipUnless(sys.platform == 'win32', 'PowerShell 5.1 required')
    def test_validate_replay_preserves_body_and_operation_id(self):
        with tempfile.TemporaryDirectory() as d:
            for body in ('-leading', 'ends with slash \\'):
                code, _, result = self.call(['validate', '--target-command', 'reply', '--url', URL, '--discussion-id', 'd', '--body=' + body, '--op-id', 'replay-test', '--state-dir', d, '--log-file', 'NUL'])
                self.assertEqual(code, 0, result)
                action = result['next_actions'][0]
                self.assertEqual(action['args']['op_id'], 'replay-test')
                command = action['command'].replace('t-gitlab', '& $py -B -X utf8 $cli', 1)
                cli = Path(__file__).resolve().parents[2] / 'scripts' / 't-gitlab.py'
                script = f"$py = '{sys.executable}'; $cli = '{cli}'; {command} --plan --state-dir '{d}' --log-file NUL"
                replay = subprocess.run(['powershell.exe', '-NoProfile', '-Command', script], capture_output=True, text=True)
                self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
                self.assertTrue(json.loads(replay.stdout)['planned'])

    def test_missing_retry_attempt_never_authorizes_repeat(self):
        class Client:
            def get(self, host, path):
                return {'id': 50, 'name': 'test', 'pipeline': {'id': 5}, 'commit': {'id': 'a' * 40}}
            def paginate(self, host, path):
                return {'items': [{'id': 50, 'name': 'test'}], 'completeness': {'comprehensive': True}}
        rec = {'op_id': 'x', 'params': {'host': 'gitlab.example.com', 'project': 'a/b', 'job_id': 50}, 'pre_write': {'existing_job_ids': [50], 'baseline_complete': True, 'post_attempted': True}}
        result, code = reconcile_job_retry(Client(), rec)
        self.assertNotEqual(code, 0)
        self.assertEqual(result['error']['code'], 'retry_reconcile_not_observed')
        self.assertNotIn('Safe to invoke', json.dumps(result))

    def test_cli_persists_retry_attempt_before_post(self):
        with tempfile.TemporaryDirectory() as d:
            class Client:
                posted = False
                def get(self, host, path):
                    job_id = 55 if path.endswith('/jobs/55') else 50
                    return {'id': job_id, 'name': 'test', 'status': 'failed' if job_id == 50 else 'running', 'pipeline': {'id': 5}, 'commit': {'id': 'a' * 40}}
                def paginate(self, host, path):
                    items = [{'id': 50, 'name': 'test'}]
                    if self.posted:
                        items.append({'id': 55, 'name': 'test'})
                    return {'items': items, 'completeness': {'comprehensive': True}}
                def post(self, host, path, data):
                    saved = StateStore(d).get_operation('retry-test')['pre_write']
                    self_test.assertTrue(saved['post_attempted'])
                    self_test.assertEqual(saved['existing_job_ids'], [50])
                    self.posted = True
                    return {'id': 55}
            self_test = self
            code, _, result = self.call(['job-retry', '--host', 'gitlab.example.com', '--project', 'a/b', '--job-id', '50', '--mode', 'lenovo-local', '--op-id', 'retry-test', '--state-dir', d, '--log-file', 'NUL'], client=Client())
            self.assertEqual(code, 0, result)
            self.assertEqual(StateStore(d).get_operation('retry-test')['pre_write']['new_job_id'], 55)

if __name__ == '__main__':
    unittest.main()
