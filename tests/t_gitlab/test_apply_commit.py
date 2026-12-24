import subprocess
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from t_gitlab.apply_commit import prepare_once, publish_prepared, resume_commit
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

    def test_dell_publish_and_resume_bridge_diagnostics_forbid_local_dp(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            source = dict(host='git.example.invalid', project='team/app', source_branch='topic', head='a' * 40)
            tip, job = 'b' * 40, '1' * 32
            url = 'https://git.example.invalid/team/app/-/merge_requests/7'
            cfg = dict(shared_lenovo_dir=tmp, queue_dir=tmp, lenovo_checkout=tmp, key_file='unused',
                       key_format='raw', lenovo_python=sys.executable)
            response = subprocess.CompletedProcess([], 0, '{"outcome":"published","sha":"' + tip + '","jobId":"' + job + '"}')

            def _seed(op_id):
                store.upsert_operation(op_id, {
                    'command': 'apply-commit', 'binding': {'url': url},
                    'source': source, 'inputCommit': 'c' * 40, 'head': source['head'], 'preparedCommit': tip,
                    'job_id': job, 'worktree': tmp, 'status': 'prepared'})

            with patch('t_gitlab.gitlab_client.GitLabClient', side_effect=AssertionError('local dp forbidden')), \
                 patch('t_gitlab.apply_commit.subprocess.run', return_value=response):
                # 1. Diagnostics returned directly from signed source-identity roundtrip
                _seed('op-source-diag')
                diag_source = {'issues': [{'kind': 'ci_failed'}], 'unknown': []}
                res1, code1 = publish_prepared(store, 'op-source-diag', cfg,
                                               lambda: dict(source, head=tip, diagnostics=diag_source))
                self.assertEqual((res1['status'], code1, res1['diagnostics']), ('published', 0, diag_source))

                # 2. Diagnostics fetched via signed overview when source-identity omits them
                _seed('op-overview-diag')
                diag_overview = {'issues': [], 'unknown': [{'field': 'approvals', 'reason': 'not_provided'}]}
                with patch('t_gitlab.apply_commit.execute_via_bridge',
                           return_value=({'ok': True, 'diagnostics': diag_overview}, 0)) as bridge:
                    res2, code2 = publish_prepared(store, 'op-overview-diag', cfg, lambda: dict(source, head=tip))
                self.assertEqual((res2['status'], code2, res2['diagnostics']), ('published', 0, diag_overview))
                self.assertEqual(bridge.call_args.kwargs['command'], 'overview')

                # 3. Unavailable fallback keeps verified success with explicit unknown reason
                _seed('op-fallback-diag')
                with patch('t_gitlab.apply_commit.execute_via_bridge',
                           side_effect=TGitlabError('bridge_down', 'offline', exit_code=3)):
                    res3, code3 = publish_prepared(store, 'op-fallback-diag', cfg, lambda: dict(source, head=tip))
                self.assertEqual((res3['status'], code3), ('published', 0))
                self.assertEqual(res3['diagnostics'], {'issues': [], 'unknown': [{'field': 'diagnostics', 'reason': 'unavailable'}]})

                # 4. resume_commit uses signed source-identity roundtrip and forbids local dp
                _seed('op-resume-diag')
                with patch('t_gitlab.apply_commit.execute_via_bridge',
                           return_value=(dict(source, ok=True, head=tip, diagnostics=diag_source), 0)):
                    res4, code4, job4 = resume_commit(store.get_operation('op-resume-diag'), cfg, store, 'op-resume-diag', 'bridge')
                self.assertEqual((res4['status'], code4, job4, res4['diagnostics']), ('published', 0, job, diag_source))
