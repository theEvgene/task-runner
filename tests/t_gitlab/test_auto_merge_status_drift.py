"""Regression tests for MR status drift (mergeable -> need_rebase/conflict) with unchanged SHA."""
from __future__ import annotations

import unittest

from test_auto_provider import ProviderTests, URL, thread


class MergeStatusDriftTests(ProviderTests):
    def test_status_drift_to_need_rebase_with_same_sha_blocks_merge(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        original_get = self.fake.get
        gets = [0]

        def drift_on_second_inspect_get(host, path):
            res = original_get(host, path)
            if "/merge_requests/" in path and path.rsplit("/", 1)[-1].isdigit():
                gets[0] += 1
                if gets[0] == 2:
                    return {**res, "detailed_merge_status": "need_rebase", "has_conflicts": False}
            return res

        self.fake.get = drift_on_second_inspect_get
        snap = self.provider.inspect(URL, self.config())
        self.assertFalse(snap["mergeable"])
        self.assertFalse(snap["eligible"])
        self.assertEqual(self.fake.put_calls, [])

        self.fake.get = original_get
        ready_snap = self.provider.inspect(URL, self.config())
        self.assertTrue(ready_snap["mergeable"])
        for overrides in (
            {"detailed_merge_status": "need_rebase", "has_conflicts": False},
            {"detailed_merge_status": "conflict", "has_conflicts": True},
        ):
            with self.subTest(overrides=overrides):
                self.fake.put_calls.clear()
                self.fake.merge_calls.clear()
                mr_reads = [0]

                def drift_on_core_prewrite(host, path):
                    res = original_get(host, path)
                    if "/merge_requests/" in path and path.rsplit("/", 1)[-1].isdigit():
                        mr_reads[0] += 1
                        if mr_reads[0] == 3:
                            return {**res, **overrides}
                    return res

                self.fake.get = drift_on_core_prewrite
                err = self.expect_error("auto_not_ready", self.provider.perform, "merge", URL, self.config(), ready_snap)
                self.assertIs(err.details.get("mutation_attempted"), False)
                self.assertEqual(self.fake.put_calls, [])
                self.assertEqual(self.fake.merge_calls, [])


if __name__ == "__main__":
    unittest.main()
