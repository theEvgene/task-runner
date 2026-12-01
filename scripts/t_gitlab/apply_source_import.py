"""Acquire a source branch through the verified first-import transport."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path, PureWindowsPath

from .bridge_stage import bridge

SCRIPTS = Path(__file__).resolve().parents[1]
DELL = SCRIPTS / 'dell_lan'


def _run(argv):
    result = subprocess.run([str(arg) for arg in argv], capture_output=True,
                            text=True, encoding='utf-8', errors='replace')
    if result.returncode:
        raise RuntimeError(f'Import command failed: {result.stderr.strip()} {result.stdout.strip()}')
    return result.stdout


def _digest(*paths):
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def acquire_source(cfg, binding, source, operation_directory):
    """Return the imported repository, refusing drift or uncertain submission."""
    directory = Path(operation_directory)
    directory.mkdir(parents=True, exist_ok=True)
    shared = Path(cfg['shared_lenovo_dir'])
    if not shared.is_dir():
        raise RuntimeError('Lenovo shared directory is not accessible from Dell')
    remote = f"https://{source['host']}/{source['project']}.git"
    identity = {'remote': remote, 'branch': source['source_branch'],
                'head': source['head'], 'repo': str(binding['repo'])}
    state_path = directory / 'source-import.json'
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        if state['identity'] != identity:
            raise RuntimeError('Source import identity changed')
    else:
        state = {'identity': identity, 'token': secrets.token_hex(8),
                 'job_id': bridge.generate_job_id()}
        # Exclusive creation records the reservation before any submission.
        with state_path.open('x', encoding='utf-8') as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
    repo_out = directory / 'source-repo'
    if repo_out.exists():
        receipt_path = directory / 'first-import-receipt.json'
        if not receipt_path.is_file() or json.loads(receipt_path.read_text(encoding='utf-8')).get('verdict') != 'imported':
            raise RuntimeError('Existing source repository lacks a verified import receipt')
        head = _run(['git', '-C', repo_out, 'rev-parse', '--verify', 'HEAD']).strip()
        if head != source['head']:
            raise RuntimeError('Imported source HEAD differs from expected head')
        return repo_out
    marker = directory / 'submit-attempted'
    if not marker.exists():
        token = state['token']
        command_file = directory / 'first-command.txt'
        checkout = str(cfg['lenovo_checkout'])
        request = json.loads(_run([
            sys.executable, DELL / 'dell_request.py', 'first', '--shared', shared,
            '--token', token, '--lenovo-skill-dir', checkout,
            '--lenovo-driver-dir', PureWindowsPath(checkout) / 'scripts' / 'dell_lan',
            '--python', cfg['lenovo_python'], '--remote-url', remote,
            '--ref-full', 'refs/heads/' + source['source_branch'],
            '--request-name', f'first-request-{token}.json',
            '--command-file', command_file, '--repo', binding['repo'],
        ]))
        key = bridge.load_key(str(cfg['key_file']), str(cfg.get('key_format', 'raw')),
                              str(cfg['queue_dir']))
        with marker.open('x', encoding='utf-8') as stream:
            stream.write(state['job_id'])
            stream.flush()
            os.fsync(stream.fileno())
        bridge.submit_job(str(cfg['queue_dir']), key, command_file.read_text(encoding='utf-8'),
                          checkout, timeout_seconds=300, max_output_bytes=65536,
                          return_files=[request['returnFile']], job_id=state['job_id'])
    common = _digest(*(DELL / name for name in
                       ('dell_lan_common.py', 'dell_lan_paths.py', 'dell_lan_queue.py')))
    _run([sys.executable, DELL / 'dell_first_import.py', '--queue', cfg['queue_dir'],
          '--key-file', cfg['key_file'], '--key-format', cfg.get('key_format', 'raw'),
          '--job-id', state['job_id'], '--shared', shared, '--repo', binding['repo'],
          '--repo-out', repo_out, '--remote-url', remote, '--branch', source['source_branch'],
          '--receipt', directory / 'first-import-receipt.json',
          '--expected-lenovo-driver-sha256', _digest(DELL / 'lenovo_first_export.py'),
          '--expected-dell-driver-sha256', _digest(DELL / 'dell_first_import.py', DELL / 'dell_first_import_verify.py'),
          '--expected-lenovo-common-sha256', common, '--expected-dell-common-sha256', common,
          '--expected-bridge-sha256', _digest(SCRIPTS / 'lan_bridge' / 'lan_bridge.py')])
    head = _run(['git', '-C', repo_out, 'rev-parse', '--verify', 'HEAD']).strip()
    if head != source['head']:
        raise RuntimeError('Imported source HEAD differs from expected head')
    return repo_out
