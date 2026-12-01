import subprocess
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from t_gitlab.apply_commit import prepare_once, publish_prepared
from t_gitlab.models import TGitlabError
from t_gitlab.state import StateStore


class PrepareOnceTest(unittest.TestCase):
    def test_lost_mr_readback_recovers_with_original_job_and_one_final_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            source = dict(host='git.example.invalid', project='team/app', source_branch='topic', head='a'*40)
            tip, job = 'b'*40, '1'*32
            store.upsert_operation('test-retry', {
                'command': 'apply-commit', 'binding': {'url': 'https://git.example.invalid/team/app/-/merge_requests/7'},
                'source': source, 'inputCommit': 'c'*40, 'head': source['head'], 'preparedCommit': tip,
                'job_id': job, 'worktree': tmp, 'status': 'prepared'})
            cfg = dict(shared_lenovo_dir=tmp, queue_dir=tmp, lenovo_checkout=tmp, key_file='unused',
                       key_format='raw', lenovo_python=sys.executable)
            probe = '2' * 32
            response = subprocess.CompletedProcess([], 0, '{"outcome":"published","sha":"' + tip + '","jobId":"' + probe + '"}')
            with patch('t_gitlab.apply_commit.subprocess.run', return_value=response) as run:
                def unavailable():
                    raise TGitlabError('gitlab_unavailable', 'offline', exit_code=1)
                unknown, code = publish_prepared(store, 'test-retry', cfg, unavailable)
                self.assertEqual((unknown['job_id'], unknown['status'], code), (job, 'unknown', 3))
                result, code = publish_prepared(store, 'test-retry', cfg, lambda: dict(source, head=tip))
                self.assertEqual((result['sha'], result['job_id'], code), (tip, job, 0))
                replay, _ = publish_prepared(store, 'test-retry', cfg, lambda: self.fail('unexpected read'))
                self.assertEqual(result, replay)
                self.assertEqual(store.get_operation('test-retry')['job_id'], job)
                self.assertEqual([c.args[0][-3:] for c in run.call_args_list], [['--job-id', job, '--reconcile']] * 2)

    def test_reuse_and_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()
            git('init')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.com')
            (repo / 'file').write_text('base')
            git('add', '.')
            git('commit', '-m', 'base')
            head = git('rev-parse', 'HEAD')
            (repo / 'file').write_text('change')
            git('commit', '-am', 'change')
            commit = git('rev-parse', 'HEAD')
            store = StateStore(Path(tmp) / 'state')
            first = prepare_once(store, 'test-op', repo, 'url', commit, lambda: {'head': head})
            with patch('t_gitlab.apply_commit.prepare', side_effect=AssertionError('prepared twice')):
                second = prepare_once(store, 'test-op', repo, 'url', commit, lambda: self.fail('read twice'))
            self.assertEqual(first, second)
            self.assertEqual(store.get_operation('test-op')['preparedCommit'], first['preparedCommit'])
            with self.assertRaises(TGitlabError):
                prepare_once(store, 'test-op', repo, 'url', head, lambda: self.fail('read on mismatch'))
