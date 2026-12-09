import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO

root = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(root / 'scripts' / 'dell_lan'), str(root / 'scripts' / 'lan_bridge')]
import branch_push
import branch_operation
import lan_bridge
from shell_command import build_for_transport
from dell_lan_common import Stop, sha256_bytes


class OperationRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.queue = self.root / 'queue'
        for folder in ('jobs', 'results'): (self.queue / folder).mkdir(parents=True)
        self.key = b'x' * 32
        self.job = '2' * 32
        self.sha = 'a' * 40
        self.config = {'operation_id':'one', 'queue':str(self.queue), 'shared':str(self.root),
                       'key_file':str(self.root / 'key'), 'worktree':str(self.root),
                       'receipt_dir':str(self.root), 'lenovo_checkout':str(self.root),
                       'dialect':'powershell', 'fetch_timeout':0.01}
        self.config_file = self.root / 'config.json'
        self.config_file.write_text(json.dumps(self.config), encoding='utf8')
        self.request = self.root / 'request.json'
        self.request.write_text(json.dumps({'state':'branch','token':'t','branch':'topic','expectedCommit':self.sha}), encoding='utf8')
        self.digest = sha256_bytes(self.request.read_bytes())
        self.driver = str(Path(sys.executable).parent / 'lenovo_publish.py')
        self.command = build_for_transport([sys.executable, self.driver, '--request', str(self.request), '--request-sha256', self.digest], 'powershell')
        self.command_file = self.root / 'command.txt'
        self.command_file.write_text(self.command, encoding='utf8')
        with branch_operation.locked(self.config) as (path, digest, _):
            record = {'schema':'branch-operation/1','binding':digest,'phase':'prepared','jobId':self.job,
                      'request':str(self.request),'requestSha256':self.digest,'commandFile':str(self.command_file),'receiptScriptPath':self.driver}
            branch_operation.write_record(path, record)
            branch_operation.write_record(self.root / ('branch-job-' + self.job + '.json'), record)

    def invoke(self):
        with patch.object(sys, 'argv', ['branch_push.py','--config',str(self.config_file)]), \
             patch.object(branch_push, 'load_bridge', return_value=lan_bridge), \
             patch.object(branch_push, 'read_key', return_value=self.key), redirect_stdout(StringIO()) as out:
            code = branch_push.main()
        return code, json.loads(out.getvalue().splitlines()[-1])

    def test_crash_after_signed_publish_before_callback_recovers_same_job(self):
        def crash(*args, **kwargs):
            self.assertEqual(kwargs['job_id'], self.job)
            kwargs['before_submit']()
            job = {'kind':'job','id':self.job,'command':self.command,'dialect':'powershell',
                   'receipt_script_path':self.driver,'working_directory':str(self.root)}
            (self.queue / 'jobs' / (self.job + '.json')).write_bytes(lan_bridge.seal(job, self.key))
            doc = {'schema':'dell-lan-publish-result/1','token':'t','outcome':'ok','stage':'readback',
                   'push':{'branch':'topic','localSha':self.sha,'observedRemoteSha':self.sha,'exitCode':0}}
            result = lan_bridge.build_result_payload(self.job, 'ok', 0, stdout=json.dumps(doc))
            (self.queue / 'results' / (self.job + '.json')).write_bytes(lan_bridge.seal(result, self.key))
            raise RuntimeError('simulated process interruption')
        with patch.object(branch_push, 'submit_managed', side_effect=crash) as submit:
            first, result = self.invoke()
            self.assertEqual((first, result['jobId'], result['outcome']), (3, self.job, 'unknown'))
            second, result = self.invoke()
            self.assertEqual((second, result['jobId'], result['outcome']), (0, self.job, 'published'))
            self.assertEqual(submit.call_count, 1)

    def test_prepublication_interruption_keeps_unknown_id_without_retry(self):
        with branch_operation.locked(self.config) as (path, _, record):
            record['phase'] = 'submitting'
            branch_operation.write_record(path, record)
        with patch.object(branch_push, 'submit_managed') as submit:
            code, result = self.invoke()
            self.assertEqual((code, result['outcome'], result['jobId']), (3, 'unknown', self.job))
            submit.assert_not_called()

    def test_prepublication_refusal_is_persisted_without_retry(self):
        def refused(*args, **kwargs):
            kwargs['before_submit']()
            raise Stop('reservation-refused')
        with patch.object(branch_push, 'submit_managed', side_effect=refused) as submit:
            code, result = self.invoke()
            self.assertEqual((code, result['outcome'], result['jobId']), (1, 'refused', None))
            code, result = self.invoke()
            self.assertEqual((code, result['outcome']), (1, 'refused'))
            self.assertEqual(submit.call_count, 1)

    def test_managed_preflight_refusal_leaves_prepared_job_retryable(self):
        with patch.object(branch_push, 'submit_managed', side_effect=Stop('request-mismatch')) as submit:
            code, result = self.invoke()
            self.assertEqual((code, result['outcome'], result['jobId']), (1, 'refused', None))
            self.assertEqual(result['dispatchState'], 'not_started')
            self.assertEqual(result['operationId'], self.config['operation_id'])
            with branch_operation.locked(self.config) as (_, _, record):
                self.assertEqual(record['phase'], 'prepared')
                self.assertEqual(record['jobId'], self.job)
            submit.assert_called_once()

    def test_uncertain_queue_io_preserves_job_id(self):
        from dell_lan_common import PUBLISH_REQUEST_SCHEMA
        request = json.loads(self.request.read_text())
        request.update(schema=PUBLISH_REQUEST_SCHEMA, lenovoCheckout=str(self.root),
                       lenovoWorktree=str(self.root / 'task'))
        with patch('dell_managed_submit.load_request', return_value=(request, self.digest)), \
             patch.object(lan_bridge, 'submit_job', side_effect=OSError('queue disconnected')) as submit:
            for _ in range(2):
                code, result = self.invoke()
                self.assertEqual((code, result['outcome'], result['jobId']), (3, 'unknown', self.job))
            self.assertEqual(submit.call_count, 1)

    def test_preselected_job_id_is_validated_and_published_immutably(self):
        with self.assertRaises(ValueError):
            lan_bridge.submit_job(str(self.queue), self.key, 'echo ok', str(self.root), job_id='bad')
        actual = lan_bridge.submit_job(str(self.queue), self.key, 'echo ok', str(self.root), job_id=self.job)
        self.assertEqual(actual, self.job)
        with self.assertRaises(lan_bridge.JobExistsError):
            lan_bridge.submit_job(str(self.queue), self.key, 'echo changed', str(self.root), job_id=self.job)

    def test_same_operation_lock_and_mismatch(self):
        changed = dict(self.config, worktree='different')
        with self.assertRaises(Stop):
            with branch_operation.locked(changed): pass
        claims = []
        def claim():
            with branch_operation.locked(self.config) as (path, _, record):
                if record['phase'] == 'prepared':
                    claims.append(record['jobId'])
                    record['phase'] = 'submitting'
                    branch_operation.write_record(path, record)
        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(claims, [self.job])


if __name__ == '__main__': unittest.main()
