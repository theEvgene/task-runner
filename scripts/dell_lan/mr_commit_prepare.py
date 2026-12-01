"""Prepare one commit on a proven local source head in an isolated clone.

This is a preparation primitive, not an MR publication command.  The caller
must independently prove the source identity and head before invoking it.
"""
import subprocess
from pathlib import Path


class PreparationError(Exception):
    code = 'preparation_failed'


class AlreadyApplied(PreparationError):
    code = 'already_applied'


class PickConflict(PreparationError):
    code = 'cherry_pick_conflict'


def _git(repo, *args, check=True):
    result = subprocess.run(['git', '-C', str(repo), *args], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        raise PreparationError(result.stderr.strip() or 'git failed')
    return result


def prepare(source, destination, head, commit, *, head_repo=None):
    """Clone local objects and cherry-pick; never modify the caller checkout.

    The destination must not exist. A conflict or empty pick is left in the
    isolated clone for inspection and is never reported as success.
    """
    source, destination = Path(source), Path(destination)
    if destination.exists():
        raise PreparationError('destination already exists')
    base_repo = Path(head_repo) if head_repo is not None else source
    head = _git(base_repo, 'rev-parse', '--verify', head + '^{commit}').stdout.strip()
    commit = _git(source, 'rev-parse', '--verify', commit + '^{commit}').stdout.strip()
    parents = _git(source, 'rev-list', '--parents', '-n', '1', commit).stdout.split()
    if len(parents) != 2:
        raise PreparationError('selected commit must have exactly one parent')
    result = subprocess.run(['git', 'clone', '--no-checkout', '--no-hardlinks',
                             '--', str(base_repo), str(destination)], text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise PreparationError(result.stderr.strip() or 'clone failed')
    if _git(destination, 'cat-file', '-e', head + '^{commit}', check=False).returncode:
        _git(destination, 'fetch', '--no-tags', str(base_repo.resolve()), head)
    if _git(destination, 'cat-file', '-e', commit + '^{commit}', check=False).returncode:
        _git(destination, 'fetch', '--no-tags', str(source.resolve()), commit)
    if _git(destination, 'merge-base', '--is-ancestor', commit, head, check=False).returncode == 0:
        raise AlreadyApplied('The selected commit is already in the source history')
    _git(destination, 'checkout', '--detach', head)
    pick = _git(destination, '-c', 'user.name=task-runner', '-c',
                'user.email=task-runner@localhost', 'cherry-pick', commit, check=False)
    if pick.returncode:
        if _git(destination, 'ls-files', '--unmerged').stdout:
            raise PickConflict('The selected commit conflicts with the current source head')
        if (_git(destination, 'rev-parse', '--verify', 'CHERRY_PICK_HEAD', check=False).returncode == 0
                and _git(destination, 'diff', '--cached', '--quiet', 'HEAD', check=False).returncode == 0
                and _git(destination, 'diff', '--quiet', check=False).returncode == 0):
            raise AlreadyApplied('The selected change is already present on the source head')
        raise PreparationError('Cherry-pick failed: ' + pick.stderr.strip())
    prepared = _git(destination, 'rev-parse', 'HEAD').stdout.strip()
    actual = _git(destination, 'rev-list', '--parents', '-n', '1', prepared).stdout.split()
    if len(actual) != 2 or actual[1] != head:
        raise PreparationError('prepared commit parent mismatch')
    return {'head': head, 'inputCommit': commit, 'preparedCommit': prepared,
            'worktree': str(destination.resolve())}
