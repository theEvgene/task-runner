import unittest
from scripts.t_gitlab.core_read import read_discussions

class TargetedDiscussions(unittest.TestCase):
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
