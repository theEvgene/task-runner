"""MR pair evidence: exact owner, branches, metadata digests and read-only drift."""

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from t_gitlab.pair_state import EvidenceError, field_digests, observe

IDENT = {"host": "gitlab.example", "project": "group/app", "project_encoded": "group%2Fapp",
         "iid": 2, "url": "https://gitlab.example/group/app/-/merge_requests/2"}
HEAD, BASE = "a" * 40, "b" * 40


class MissingBranch(Exception):
    details = {"http_status": 404}


class Client:
    def __init__(self):
        self.calls = []
        self.mr = {"iid": 2, "web_url": IDENT["url"], "source_project_id": 9, "target_project_id": 9,
                   "state": "opened", "sha": HEAD, "source_branch": "feature", "target_branch": "main",
                   "draft": True, "title": "Draft: a title", "description": "private text\n"}
        self.drift = False
        self.source_missing = False

    def get(self, host, path):
        assert host == IDENT["host"]
        self.calls.append(path)
        if path == "/projects/group%2Fapp":
            return {"id": 9, "path_with_namespace": "group/app"}
        if path.endswith("/merge_requests/2"):
            result = copy.deepcopy(self.mr)
            if self.drift and self.calls.count(path) == 2:
                result["description"] = "changed"
            return result
        if path.endswith("/branches/feature"):
            if self.source_missing:
                raise MissingBranch()
            return {"name": "feature", "commit": {"id": HEAD}}
        if path.endswith("/branches/main"):
            return {"name": "main", "commit": {"id": BASE}}
        raise AssertionError(path)


class PairStateTests(unittest.TestCase):
    def test_exact_ref_and_metadata_digest_no_content(self):
        client = Client()
        result = observe(client, IDENT)
        self.assertEqual(result["head_sha"], HEAD)
        self.assertEqual(result["target_sha"], BASE)
        self.assertEqual(result["source_sha"], HEAD)
        self.assertEqual(result["title_sha256"], field_digests("a title", None, True)["title_sha256"])
        self.assertNotIn("private text", json.dumps(result))
        self.assertEqual(len(client.calls), 8)

    def test_fork_and_wrong_identity_refuse(self):
        for field, value in (("source_project_id", 8), ("target_project_id", 8), ("iid", 3), ("web_url", "https://wrong")):
            with self.subTest(field=field):
                client = Client()
                client.mr[field] = value
                with self.assertRaisesRegex(EvidenceError, "mr_identity_unproven"):
                    observe(client, IDENT)

    def test_metadata_drift_refuses(self):
        client = Client()
        client.drift = True
        with self.assertRaisesRegex(EvidenceError, "mr_snapshot_changed"):
            observe(client, IDENT)

    def test_open_mr_head_drift_refuses(self):
        client = Client()
        client.mr["sha"] = "c" * 40
        with self.assertRaisesRegex(EvidenceError, "mr_head_drift"):
            observe(client, IDENT)

    def test_merged_mr_can_have_deleted_source(self):
        client = Client()
        client.mr.update(state="merged", merge_commit_sha=BASE)
        client.source_missing = True
        result = observe(client, IDENT)
        self.assertEqual(result["state"], "merged")
        self.assertEqual(result["merge_sha"], BASE)
        self.assertIsNone(result["source_sha"])

    def test_no_description_field_is_not_empty_description(self):
        client = Client()
        del client.mr["description"]
        with self.assertRaisesRegex(EvidenceError, "metadata_unavailable"):
            observe(client, IDENT)


if __name__ == "__main__":
    unittest.main()
