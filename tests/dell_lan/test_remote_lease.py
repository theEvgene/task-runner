import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts' / 'dell_lan'))
from dell_lan_common import Stop
from lenovo_remote import push, remote_head

class RemoteLeaseTest(unittest.TestCase):
    def test_lease_success_mismatch_and_ancestor_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(cwd, *args):
                return subprocess.check_output(['git', '-C', str(cwd), *args], stderr=subprocess.DEVNULL, text=True).strip()
            git(root, 'init', '--bare', 'remote.git')
            git(root, 'init', 'work')
            work = root / 'work'
            git(work, 'config', 'user.email', 'test@example.com')
            git(work, 'config', 'user.name', 'Test')
            git(work, 'remote', 'add', 'origin', str(root / 'remote.git'))
            def commit(value):
                (work / 'file').write_text(value)
                git(work, 'add', 'file')
                git(work, 'commit', '-m', value)
                return git(work, 'rev-parse', 'HEAD')
            old = commit('old')
            git(work, 'push', 'origin', f'{old}:refs/heads/topic')
            middle = commit('middle')
            new = commit('new')
            request = {'authorized': ['push'], 'branch': 'topic', 'state': 'branch', 'expectedCommit': new, 'expectedRemoteSha': old}
            self.assertEqual(push(request, work, {}), new)
            git(work, 'push', '--force', 'origin', f'{middle}:refs/heads/topic')
            with self.assertRaises(Stop):
                push(request, work, {})
            self.assertEqual(remote_head(work, 'topic'), middle)
            request['expectedRemoteSha'] = 'f' * 40
            with self.assertRaises(Stop):
                push(request, work, {})
            self.assertEqual(remote_head(work, 'topic'), middle)

if __name__ == '__main__':
    unittest.main()
