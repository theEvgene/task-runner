import sys
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts' / 'dell_lan'))
from dell_managed_binding import driver_argv, bind_command
from dell_lan_common import PUBLISH_REQUEST_SCHEMA, Stop
import lenovo_publish
import branch_push
from contextlib import redirect_stdout
from io import StringIO
from shell_command import build_for_transport
from lenovo_remote import preflight, branch_preflight, push, remote_head, verify_push_destination


class PushBoundaries(unittest.TestCase):
    def test_generated_powershell_preserves_unc(self):
        path = r'\\server\share\request.json'
        parts = [sys.executable, str(Path(sys.executable).parent / 'lenovo_publish.py'),
                 '--request', path, '--request-sha256', 'a' * 64]
        self.assertEqual(driver_argv(build_for_transport(parts, 'powershell'), 'powershell')[2], path)

    def test_binding_rejects_wrong_path(self):
        path = Path(sys.executable).parent / 'request.json'
        driver = Path(sys.executable).parent / 'lenovo_publish.py'
        parts = [sys.executable, str(driver), '--request', str(path),
                 '--request-sha256', 'a' * 64]
        command = build_for_transport(parts, 'powershell')
        bind_command(command, path, 'a' * 64, PUBLISH_REQUEST_SCHEMA, 'powershell')
        with self.assertRaises(Stop):
            bind_command(command, path.with_name('other.json'), 'a' * 64,
                         PUBLISH_REQUEST_SCHEMA, 'powershell')

    def test_branch_success_never_calls_mr(self):
        request = {'token': 'x', 'authorized': ['import', 'push'],
                   'reconcileOnly': False, 'state': 'branch',
                   'lenovoCheckout': '.', 'expectedCommit': 'a' * 40}
        with patch.object(lenovo_publish, 'validated', return_value=request), \
             patch.object(lenovo_publish, 'verify_bundle', return_value=Path('bundle')), \
             patch.object(lenovo_publish, 'bundle_tip', return_value='a' * 40), \
             patch.object(lenovo_publish, 'import_once', return_value=Path('.')), \
             patch.object(lenovo_publish, 'preflight') as mr_preflight, \
             patch.object(lenovo_publish, 'branch_preflight'), \
             patch.object(lenovo_publish, 'verify_push_destination'), \
             patch.object(lenovo_publish, 'push', side_effect=lambda req, worktree, result: result.update(push={'branch': 'topic', 'localSha': 'a' * 40, 'observedRemoteSha': 'a' * 40, 'exitCode': 0})), \
             patch.object(lenovo_publish, 'publish') as mr:
            self.assertEqual(lenovo_publish.main(['--request', 'x', '--request-sha256', 'a']), 0)
            mr.assert_not_called()
            mr_preflight.assert_not_called()

    def test_resume_flags_without_job_never_submit(self):
        for flag in ('--reconcile', '--request', '--request-sha256'):
            argv = ['branch_push.py', '--config', 'missing', flag]
            if flag != '--reconcile': argv.append('value')
            with patch.object(sys, 'argv', argv), patch.object(branch_push, 'submit_managed') as submit, redirect_stdout(StringIO()):
                self.assertEqual(branch_push.main(), 1)
                submit.assert_not_called()

    def test_reconcile_mismatch_is_unknown_and_never_calls_mr(self):
        request = {'token': 'x', 'authorized': ['reconcile'], 'reconcileOnly': True,
                   'state': 'branch', 'lenovoCheckout': '.', 'lenovoWorktree': '.',
                   'expectedCommit': 'a' * 40, 'branch': 'topic'}
        with patch.object(lenovo_publish, 'validated', return_value=request), \
             patch.object(lenovo_publish, 'verify_bundle', return_value=Path('bundle')), \
             patch.object(lenovo_publish, 'bundle_tip', return_value='a' * 40), \
             patch.object(lenovo_publish, 'verify_push_destination'), \
             patch.object(lenovo_publish, 'remote_head', return_value=None), \
             patch.object(lenovo_publish, 'observe') as mr, redirect_stdout(StringIO()):
            self.assertEqual(lenovo_publish.main(['--request', 'x', '--request-sha256', 'a']), 3)
            mr.assert_not_called()

    def test_branch_preflight_checks_target_without_mr(self):
        request = {'targetBranch': 'origin/release', 'expectedBaseSha': 'a' * 40}
        with patch('lenovo_remote.remote_head', return_value=None), self.assertRaises(Stop):
            branch_preflight(request, Path('.'), {})
        with patch('lenovo_remote.remote_head', return_value='a' * 40) as head, patch('lenovo_remote.run') as mr:
            branch_preflight(request, Path('.'), {})
            head.assert_called_once_with(Path('.'), 'origin/release')
            mr.assert_not_called()

    def test_branch_push_uses_immutable_commit_refspec(self):
        request = {'state':'branch', 'authorized':['push'], 'branch':'team/topic', 'expectedCommit':'a' * 40}
        with patch('lenovo_remote.run', return_value=SimpleNamespace(returncode=0)), \
             patch('lenovo_remote.remote_head', return_value='a' * 40):
            with patch('lenovo_remote.run', return_value=SimpleNamespace(returncode=0)) as run:
                result = {}
                push(request, Path('.'), result)
        self.assertEqual(run.call_args.args[0][-1], 'a' * 40 + ':refs/heads/team/topic')
        self.assertEqual(result['push']['observedRemoteSha'], 'a' * 40)

    def test_real_local_push_uses_selected_commit_even_if_branch_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, repo = root / 'remote.git', root / 'repo'
            def git(*args, cwd=root):
                return subprocess.run(['git', *map(str, args)], cwd=cwd, check=True,
                                      capture_output=True, text=True).stdout.strip()
            git('init', '--bare', remote)
            git('init', '-b', 'topic', repo)
            git('config', 'user.email', 'a@example.test', cwd=repo)
            git('config', 'user.name', 'Test', cwd=repo)
            (repo / 'data').write_text('first', encoding='utf-8')
            git('add', 'data', cwd=repo)
            git('commit', '-m', 'first', cwd=repo)
            selected = git('rev-parse', 'HEAD', cwd=repo)
            git('tag', '-a', 'fixture-tag', '-m', 'private local tag', selected, cwd=repo)
            git('config', 'push.followTags', 'true', cwd=repo)
            (repo / 'data').write_text('second', encoding='utf-8')
            git('commit', '-am', 'second', cwd=repo)
            git('remote', 'add', 'origin', remote, cwd=repo)
            result = {}
            push({'state':'branch', 'authorized':['push'], 'branch':'topic',
                  'expectedCommit':selected}, repo, result)
            self.assertEqual(git('--git-dir', remote, 'rev-parse', 'refs/heads/topic'), selected)
            self.assertEqual(git('--git-dir', remote, 'tag', '--list'), '')
            self.assertEqual(result['push']['observedRemoteSha'], selected)
            branch_preflight({'targetBranch':'topic', 'expectedBaseSha':selected}, repo, {})

    def test_preflight_qualifies_whole_target(self):
        with patch('lenovo_remote.run', return_value=SimpleNamespace(stdout='{}', stderr='', returncode=0)) as run:
            preflight({'targetBranch': 'team/base'}, Path('.'), Path('.'), {})
        args = run.call_args.args[0]
        self.assertEqual(args[args.index('--base') + 1], 'origin/team/base')

    def test_destination_requires_matching_fetch_and_push(self):
        request = {'host': 'git.example.test', 'project': 'group/example'}
        with patch('lenovo_remote.git_ok', side_effect=[(True, 'https://git.example.test/group/example.git'),
                                                        (True, 'git@git.example.test:group/example.git')]):
            verify_push_destination(request, Path('.'))
        with patch('lenovo_remote.git_ok', side_effect=[(True, 'https://git.example.test/group/example.git'),
                                                        (True, 'https://other.example.test/group/example.git')]), self.assertRaises(Stop):
            verify_push_destination(request, Path('.'))

    def test_origin_prefix_is_part_of_literal_target_name(self):
        with patch('lenovo_remote.run', return_value=SimpleNamespace(stdout='{}', stderr='', returncode=0)) as run:
            preflight({'targetBranch': 'origin/team/base'}, Path('.'), Path('.'), {})
        args = run.call_args.args[0]
        self.assertEqual(args[args.index('--base') + 1], 'origin/origin/team/base')

    def test_remote_ref_is_exact(self):
        with patch('lenovo_remote.git_ok', return_value=(True, 'a' * 40 + '\trefs/heads/other/topic\n')) as git:
            self.assertIsNone(remote_head(Path('.'), 'topic'))
        self.assertEqual(git.call_args.args[-1], 'refs/heads/topic')


if __name__ == '__main__':
    unittest.main()
