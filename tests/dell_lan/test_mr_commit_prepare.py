import importlib.util
import subprocess
from pathlib import Path

import tempfile
import unittest

spec = importlib.util.spec_from_file_location('mr_commit_prepare', Path(__file__).resolve().parents[2] / 'scripts/dell_lan/mr_commit_prepare.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


class PrepareCommitTests(unittest.TestCase):
    def test_prepares_one_commit_without_changing_checkout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp_path = Path(tmp.name)
        repo = tmp_path / 'repo'
        repo.mkdir()
        git(repo, 'init')
        git(repo, 'config', 'user.name', 'Test')
        git(repo, 'config', 'user.email', 'test@example.com')
        (repo / 'file').write_text('base')
        git(repo, 'add', 'file')
        git(repo, 'commit', '-m', 'base')
        base = git(repo, 'rev-parse', 'HEAD')
        (repo / 'file').write_text('change')
        git(repo, 'commit', '-am', 'change')
        selected = git(repo, 'rev-parse', 'HEAD')
        (repo / 'untracked').write_text('preserve')
        result = module.prepare(repo, tmp_path / 'prepared', base, selected)
        assert git(tmp_path / 'prepared', 'rev-parse', 'HEAD^') == base
        assert result['inputCommit'] == selected
        assert git(repo, 'rev-parse', 'HEAD') == selected
        assert (repo / 'untracked').read_text() == 'preserve'
        with self.assertRaises(module.PreparationError):
            module.prepare(repo, tmp_path / 'prepared', base, selected)
        with self.assertRaises(module.AlreadyApplied):
            module.prepare(repo, tmp_path / 'already', selected, selected)
        git(repo, 'checkout', '-qb', 'diverged', base)
        (repo / 'file').write_text('diverged')
        git(repo, 'commit', '-am', 'diverged')
        diverged = git(repo, 'rev-parse', 'HEAD')
        with self.assertRaises(module.PickConflict):
            module.prepare(repo, tmp_path / 'conflict', diverged, selected)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), diverged)
        self.assertEqual((repo / 'untracked').read_text(), 'preserve')
