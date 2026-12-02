import unittest
import tempfile
from pathlib import Path
from scripts.t_gitlab.core_read import read_discussions
from scripts.t_gitlab.bridge_stage import build_lenovo_argv
from scripts.t_gitlab.state import StateStore, compute_op_request_digest
from test_slice_discussions_reply import FakeGitLabAPI, GitLabClient, Slice1DiscussionsReplyTests, _run_cli

class TargetedDiscussions(unittest.TestCase):
    def test_public_selector_replay_and_resume(self):
        url = Slice1DiscussionsReplyTests.MR_URL
        with tempfile.TemporaryDirectory() as d:
            common = ['--mode', 'lenovo-local', '--state-dir', d, '--chunk-dir', d, '--log-file', str(Path(d) / 'log')]
            code, plan = _run_cli(['validate', '--target-command', 'discussions', '--url', url + '#note_101'] + common)
            self.assertEqual(code, 0)
            self.assertIn('--note-id 101', plan['next_actions'][0]['command'])
            argv, *_ = build_lenovo_argv('discussions', plan['validated_params'], {'lenovo_checkout': 'X:/repo', 'lenovo_python': 'python'}, 'test')
            self.assertIn('--note-id', argv)
            fake = FakeGitLabAPI()
            args = ['discussions', '--url', url + '#note_101', '--op-id', 'exact'] + common
            code, first = _run_cli(args, GitLabClient(runner=fake))
            self.assertEqual(code, 0)
            self.assertEqual(first['discussions'][0]['id'], 'disc-bot-1')
            self.assertEqual(first['discussions'][0]['latest_note']['id'], 102)
            self.assertEqual(first['discussions'][0]['note_url'], url + '#note_102')
            code, explicit = _run_cli(['discussions', '--url', url, '--note-id', '101', '--op-id', 'explicit'] + common, GitLabClient(runner=fake))
            self.assertEqual(code, 0)
            self.assertEqual(explicit['discussions'], first['discussions'])
            count = len(fake.calls)
            self.assertEqual(_run_cli(args, GitLabClient(runner=fake))[0], 0)
            self.assertEqual(_run_cli(['resume', '--op-id', 'exact'] + common, GitLabClient(runner=fake))[0], 0)
            self.assertEqual(len(fake.calls), count)
            old = {'url': url, 'unresolved': False, 'include_system': False}
            StateStore(d).upsert_operation('legacy', {'command': 'discussions', 'params': old, 'request_digest': compute_op_request_digest('discussions', old), 'status': 'completed'})
            self.assertEqual(_run_cli(['discussions', '--url', url, '--op-id', 'legacy'] + common, GitLabClient(runner=fake))[0], 0)

    def test_direct_and_old_anchor(self):
        thread = {"id": "abc", "notes": [{"id": 101, "body": "old"}, {"id": 102, "body": "reply"}]}
        class Client:
            gets = 0
            lists = 0
            def get(self, host, path):
                self.gets += 1
                self.path = path
                return thread
            def paginate(self, host, path):
                self.lists += 1
                return {"items": [thread, {"id": "other", "notes": [{"id": 103}]}], "completeness": {"comprehensive": True, "truncated": False, "server_limits_hit": False, "reasons": []}}
        client = Client()
        url = "https://gitlab.example.com/group/project/-/merge_requests/1"
        direct, code = read_discussions(client, mr_url=url, discussion_id="abc")
        self.assertEqual((code, client.gets, client.lists), (0, 1, 0))
        self.assertTrue(client.path.endswith('/discussions/abc'))
        selected, code = read_discussions(client, mr_url=url, note_id=101)
        self.assertEqual(code, 0)
        self.assertEqual(len(selected["discussions"]), 1)
        self.assertEqual(selected["discussions"][0]["latest_note"]["id"], 102)
        self.assertEqual(selected["discussions"][0]["note_url"], url + "#note_102")
        thread['id'] = 'wrong'
        self.assertEqual(read_discussions(client, mr_url=url, discussion_id='abc')[1], 6)
