import unittest
import tempfile
from pathlib import Path
from scripts.t_gitlab.core_read import read_discussions
from scripts.t_gitlab.bridge_stage import build_lenovo_argv
from scripts.t_gitlab.state import StateStore, compute_op_request_digest
from test_slice_discussions_reply import FakeGitLabAPI, GitLabClient, Slice1DiscussionsReplyTests, _run_cli

class TargetedDiscussions(unittest.TestCase):
    def test_overlapping_exact_reads_reuse_the_first_result(self):
        from argparse import Namespace
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from t_gitlab.cli_exec import execute_local
        from t_gitlab.state import StateStore

        entered, release, competing = Event(), Event(), Event()
        first = FakeGitLabAPI()
        body = "x" * 23600
        first.discussions[0]["notes"][1]["body"] = body
        second = FakeGitLabAPI()
        second.discussions[0]["notes"][1]["id"] = 105
        url = Slice1DiscussionsReplyTests.MR_URL
        def delayed(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return first(*args, **kwargs)

        class CompetingStore(StateStore):
            def operation_lock(self, op_id):
                competing.set()
                return super().operation_lock(op_id)

        with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(max_workers=2) as pool:
            def read(store, runner):
                return execute_local("discussions", {"url": url, "discussion_id": "disc-bot-1", "unresolved": False, "include_system": False},
                                     GitLabClient(runner=runner), Namespace(chunk_dir=d, op_id="same-op"),
                                     store, "same-op", "lenovo-local")
            one = pool.submit(read, StateStore(d), delayed)
            try:
                self.assertTrue(entered.wait(5))
                two = pool.submit(read, CompetingStore(d), second)
                self.assertTrue(competing.wait(5))
            finally:
                release.set()
            for result, code in (one.result(), two.result()):
                self.assertEqual(code, 0)
                self.assertEqual(result["discussions"][0]["note_url"], url + "#note_102")
                self.assertTrue(result["discussions"][0]["latest_note"]["body_truncated"])
            from scripts.t_gitlab.chunks import read_chunk
            chunks = result["chunks"]
            parts = []
            for page in range(1, chunks["total_chunks"] + 1):
                for thread in read_chunk(chunks["handle"], page, chunk_dir=d)["data"]:
                    self.assertEqual(thread["id"], "disc-bot-1")
                    parts.extend(note for note in thread["notes"] if note["id"] == 102)
            self.assertEqual([p["body_part"] for p in parts], list(range(1, len(parts) + 1)))
            self.assertTrue(all(p["body_total_parts"] == len(parts) for p in parts))
            self.assertEqual("".join(p["body"] for p in parts), body)
            self.assertFalse(second.calls)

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
            invalid, _ = _run_cli(['discussions', '--url', url, '--note-id', '1' * 4301] + common, GitLabClient(runner=fake))
            self.assertEqual(invalid, 2)
            self.assertFalse(fake.calls)
            args = ['discussions', '--url', url + '#note_101'] + common
            code, first = _run_cli(args, GitLabClient(runner=fake))
            self.assertEqual(code, 0)
            self.assertEqual(first['discussions'][0]['id'], 'disc-bot-1')
            self.assertEqual(first['discussions'][0]['latest_note']['id'], 102)
            self.assertEqual(first['discussions'][0]['note_url'], url + '#note_102')
            code, explicit = _run_cli(['discussions', '--url', url, '--note-id', '101', '--op-id', 'explicit'] + common, GitLabClient(runner=fake))
            self.assertEqual(code, 0)
            self.assertEqual(explicit['discussions'], first['discussions'])
            count = len(fake.calls)
            operation = ['--op-id', first['op_id']]
            self.assertEqual(_run_cli(args + operation, GitLabClient(runner=fake))[0], 0)
            self.assertEqual(_run_cli(['status', *operation] + common, GitLabClient(runner=fake))[0], 0)
            resumed_code, resumed = _run_cli(['resume', *operation] + common, GitLabClient(runner=fake))
            self.assertEqual(resumed_code, 0)
            self.assertEqual(resumed['discussions'], first['discussions'])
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
        with tempfile.TemporaryDirectory() as chunk_dir:
            handles = set()
            for op in ("case-AB", "case-ab", "x" * 64, "valid..op"):
                result, code = read_discussions(client, mr_url=url, discussion_id="abc", handle_prefix=op, chunk_dir=chunk_dir)
                self.assertEqual(code, 0)
                handles.add(result["chunks"]["handle"].lower())
            self.assertEqual(len(handles), 4)
        del thread['id']
        self.assertEqual(read_discussions(client, mr_url=url, note_id=101)[1], 6)
        thread['id'] = 'wrong'
        self.assertEqual(read_discussions(client, mr_url=url, discussion_id='abc')[1], 6)
