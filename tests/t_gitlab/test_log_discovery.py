import json
import os
import base64
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[2] / 'scripts' / 't-gitlab.py'


class LogDiscoveryTest(unittest.TestCase):
    def test_help_paths_and_discovery_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, T_GITLAB_LOG_FILE='env/events.jsonl')

            def run(*args):
                return subprocess.run([sys.executable, str(CLI), *args], cwd=root, env=env,
                                      encoding='utf-8', capture_output=True)

            human = run('--help', '--log-file', 'override/events.jsonl')
            self.assertEqual(human.returncode, 0)
            override = root / 'override' / 'events.jsonl'
            self.assertIn(str(override), human.stdout)
            encoded = base64.b64encode(str(override).encode('utf-8')).decode('ascii')
            self.assertIn(f"FromBase64String('{encoded}')", human.stdout)
            self.assertIn('Get-Content -LiteralPath $log -Encoding utf8 -Tail 20', human.stdout)
            quoted = run('--help', '--log-file', "it’s 'quoted' path/events.jsonl")
            encoded = base64.b64encode(str(root / "it’s 'quoted' path" / 'events.jsonl').encode('utf-8')).decode('ascii')
            self.assertIn(f"FromBase64String('{encoded}')", quoted.stdout)
            powershell = shutil.which('powershell')
            if powershell:
                snippet = quoted.stdout.split('PowerShell: ', 1)[1].strip()
                tail = subprocess.run([powershell, '-NoProfile', '-Command', snippet],
                                      text=True, capture_output=True)
                self.assertEqual(tail.returncode, 0, tail.stderr)
                self.assertEqual(json.loads(tail.stdout)['exit_code'], 0)
            machine = run('--help', '--json', '--log-file=override/events.jsonl')
            self.assertEqual(json.loads(machine.stdout)['log_file'], str(override))
            self.assertEqual(json.loads(run('--help', '--json').stdout)['log_file'], str(root / 'env' / 'events.jsonl'))
            self.assertEqual(run().returncode, 0)
            self.assertEqual(run('overview', '--help').returncode, 0)
            self.assertEqual(run('unknown', '--help').returncode, 2)
            self.assertEqual(run('overview', '--bogus', '--log-file=override/events.jsonl').returncode, 2)
            self.assertEqual(run('overview', '--bogus', '--log-file', 'ignored.jsonl', '--log-file=override/events.jsonl').returncode, 2)
            self.assertEqual(run('reply', '--body=private-fixture-body', '--bogus', '--log-file=override/events.jsonl').returncode, 2)
            self.assertEqual(run('--log-file=override/events.jsonl', 'overview', '--', '--log-file=ignored.jsonl').returncode, 2)
            events = [json.loads(line) for line in override.read_text().splitlines()]
            self.assertEqual([event['exit_code'] for event in events], [0, 0, 2, 2, 2, 2])
            self.assertNotIn('private-fixture-body', json.dumps(events))
            self.assertFalse((root / 'ignored.jsonl').exists())
            env_events = [json.loads(line) for line in (root / 'env' / 'events.jsonl').read_text().splitlines()]
            self.assertEqual([event['exit_code'] for event in env_events], [0, 0, 0, 2])
            self.assertEqual(env_events[-1]['error_code'], 'unknown_command')

            malformed = run('overview', '--private-unknown-flag', '--log-file', '--help')
            self.assertEqual(malformed.returncode, 2)
            self.assertEqual(malformed.stderr, '')
            self.assertFalse((root / '--help').exists())
            self.assertEqual(run('reply', '--body=private-fixture-body', '--op-id=bad').returncode, 2)
            latest = (root / 'env' / 'events.jsonl').read_text(encoding='utf-8').splitlines()[-2:]
            self.assertEqual([json.loads(line)['exit_code'] for line in latest], [2, 2])
            self.assertNotIn('private-fixture-body', ''.join(latest))
            for filename in ('-1', '-'):
                self.assertEqual(run('overview', '--bogus', '--log-file', filename).returncode, 2)
                self.assertEqual(json.loads((root / filename).read_text())['exit_code'], 2)

    def test_default_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, USERPROFILE=tmp, HOME=tmp)
            env.pop('T_GITLAB_LOG_FILE', None)
            proc = subprocess.run([sys.executable, str(CLI), '--help', '--json'], env=env,
                                  encoding='utf-8', capture_output=True)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)['log_file'], str(Path(tmp) / '.config' / 'task-runner' / 'logs' / 't-gitlab.jsonl'))


if __name__ == '__main__':
    unittest.main()
