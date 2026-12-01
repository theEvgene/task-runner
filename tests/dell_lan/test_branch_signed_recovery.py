import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(root / 'scripts' / 'dell_lan'), str(root / 'scripts' / 'lan_bridge')]
import branch_push
import lan_bridge
from shell_command import build_for_transport
from dell_lan_common import sha256_bytes


class SignedBranchRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.queue = base / 'queue'
        for name in ('jobs', 'results'):
            (self.queue / name).mkdir(parents=True)
        self.key = b'k' * 32
        self.job_id = '1' * 32
        self.request = base / 'request.json'
        self.sha = 'a' * 40
        self.request.write_text(json.dumps({'state':'branch', 'token':'token', 'branch':'topic', 'expectedCommit':self.sha}), encoding='utf8')
        self.digest = sha256_bytes(self.request.read_bytes())
        driver = str(Path(sys.executable).parent / 'lenovo_publish.py')
        cmd = build_for_transport([sys.executable, driver, '--request', str(self.request), '--request-sha256', self.digest], 'powershell')
        job = {'kind':'job', 'id':self.job_id, 'command':cmd, 'dialect':'powershell', 'receipt_script_path':driver, 'working_directory':str(base)}
        (self.queue / 'jobs' / (self.job_id + '.json')).write_bytes(lan_bridge.seal(job, self.key))
        self.config = base / 'config.json'
        self.config.write_text(json.dumps({'queue':str(self.queue), 'shared':str(base), 'key_file':str(base / 'key'), 'worktree':str(base), 'receipt_dir':str(base), 'fetch_timeout':0.01}), encoding='utf8')
        (base / ('branch-job-' + self.job_id + '.json')).write_text(json.dumps({'request':str(self.request), 'requestSha256':self.digest}), encoding='utf8')

    def result(self, outcome, stage, status, code):
        doc = {'schema':'dell-lan-publish-result/1', 'token':'token', 'outcome':outcome, 'stage':stage,
               'push':{'branch':'topic', 'localSha':self.sha, 'observedRemoteSha':self.sha, 'exitCode':0}}
        payload = lan_bridge.build_result_payload(self.job_id, status, code, stdout=json.dumps(doc))
        (self.queue / 'results' / (self.job_id + '.json')).write_bytes(lan_bridge.seal(payload, self.key))

    def call(self, reconcile=False):
        args = ['branch_push.py', '--config', str(self.config), '--job-id', self.job_id]
        if reconcile: args.append('--reconcile')
        out = StringIO()
        with patch.object(sys, 'argv', args), patch.object(branch_push, 'load_bridge', return_value=lan_bridge), \
             patch.object(branch_push, 'read_key', return_value=self.key), \
             patch.object(lan_bridge, 'submit_job', side_effect=RuntimeError('probe attempted')) as submit, redirect_stdout(out):
            code = branch_push.main()
        return code, json.loads(out.getvalue().splitlines()[-1]), submit.call_count

    def test_signed_success_and_refusal_never_schedule_probe(self):
        for outcome, stage, status, exit_code, expected in [('ok', 'readback', 'ok', 0, 'published'), ('refused', 'preflight', 'error', 1, 'refused')]:
            self.result(outcome, stage, status, exit_code)
            code, result, calls = self.call(True)
            self.assertEqual(result['outcome'], expected)
            self.assertEqual(calls, 0)
            if expected == 'refused': self.assertEqual(result['stage'], 'preflight')
            self.assertEqual(code, 0 if expected == 'published' else 1)
            code, result, calls = self.call(False)
            self.assertEqual(calls, 0)
            self.assertEqual(result['outcome'], expected)

    def test_only_terminal_unknown_permits_probe(self):
        code, result, calls = self.call(True)
        self.assertEqual((code, calls, result['outcome']), (3, 0, 'unknown'))
        self.result('unknown', 'push', 'error', 3)
        code, result, calls = self.call(True)
        self.assertEqual((code, calls, result['outcome']), (3, 1, 'unknown'))
        self.assertNotEqual(result['jobId'], self.job_id)
        self.assertTrue((self.config.parent / ('branch-job-' + result['jobId'] + '.json')).is_file())


if __name__ == '__main__': unittest.main()
