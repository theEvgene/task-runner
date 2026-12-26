"""Parameterized regression tests for second-read PR identity checks."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
TESTS_DIR = Path(__file__).resolve().parent
with mock.patch.object(sys, "path", [str(SCRIPTS_DIR), str(TESTS_DIR), *sys.path]):
    import dell_mirror_publish  # noqa: E402
    import dell_mr_history_publish  # noqa: E402
    import github_ops  # noqa: E402
    from test_mirror_mr_metadata_encoding import TestPublishMetadataSync  # noqa: E402


class TestSecondReadIdentityGuard(unittest.TestCase):
    def test_second_read_mismatch_aborts_before_edit_and_unchanged_succeeds(self):
        cases = TestPublishMetadataSync()
        mutations = (
            ("unchanged", {}),
            ("marker", {"body": "Mirror of https://gitlab.example/group/repo/-/merge_requests/999\n\nstale\n"}),
            ("number", {"number": 999}),
            ("headRefName", {"headRefName": "feat/other"}),
            ("baseRefName", {"baseRefName": "release/other"}),
            ("headRefOid", {"headRefOid": "f" * 40}),
            ("baseRefOid", {"baseRefOid": "0" * 40}),
        )

        for mode in ("open", "history"):
            for label, patch in mutations:
                with self.subTest(mode=mode, mutation=label):
                    if mode == "open":
                        state, first_pr = cases._open_case(drift=True)
                        exported = None
                    else:
                        state, exported, first_pr = cases._history_case(drift=True)

                    second_pr = dict(first_pr, **patch)
                    if mode == "history" and label == "marker":
                        second_pr["body"] = (
                            "Review copy of https://gitlab.example/group/repo/-/merge_requests/999 "
                            "(merged, historical).\n\nstale\n"
                        )

                    view_responses = [dict(first_pr), dict(second_pr)]
                    if label == "unchanged":
                        expected_title = (
                            state["title"]
                            if mode == "open"
                            else dell_mr_history_publish.history_title(state)
                        )
                        expected_body = (
                            f"Mirror of {state['mrUrl']}\n\n"
                            f"Source: {state['sourceBranch']}@{state['sourceSha']}\n"
                            f"Target: {state['targetBranch']}@{state['targetSha']}\n\n"
                            f"{state['description']}"
                        ).strip() + "\n" if mode == "open" else dell_mr_history_publish.history_body(state, exported)
                        view_responses.append(dict(second_pr, title=expected_title, body=expected_body))

                    edit_calls: list[tuple[str, ...]] = []

                    def fake_gh(*args: str, input_text: str | None = None) -> str:
                        if args[:2] == ("pr", "list"):
                            return json.dumps([first_pr])
                        if args[:2] == ("pr", "view"):
                            return json.dumps(view_responses.pop(0))
                        if args[:2] == ("pr", "edit"):
                            edit_calls.append(args)
                            return ""
                        raise AssertionError(f"unexpected gh call: {args!r}")

                    refs = {
                        first_pr["headRefName"]: first_pr["headRefOid"].lower(),
                        first_pr["baseRefName"]: first_pr["baseRefOid"].lower(),
                    }

                    with (
                        mock.patch.object(github_ops, "_gh", side_effect=fake_gh),
                        mock.patch.object(github_ops, "mirror_refs", return_value=refs),
                    ):
                        if mode == "open":
                            if label == "unchanged":
                                result = dell_mirror_publish.adopt_or_create(
                                    github_ops, Path("."), "org/repo", state
                                )
                                self.assertTrue(result.get("reconciled"))
                                self.assertEqual(len(edit_calls), 2)
                            else:
                                with self.assertRaises(github_ops.GithubError):
                                    dell_mirror_publish.adopt_or_create(
                                        github_ops, Path("."), "org/repo", state
                                    )
                                self.assertEqual(edit_calls, [])
                        else:
                            with mock.patch.object(
                                dell_mr_history_publish,
                                "diff_digest",
                                return_value=(exported["authoritativeDigest"], exported["authoritativeFiles"]),
                            ):
                                if label == "unchanged":
                                    result = dell_mr_history_publish.adopt_or_create_history(
                                        github_ops, Path("."), "org/repo", state, exported
                                    )
                                    self.assertTrue(result.get("reconciled"))
                                    self.assertEqual(len(edit_calls), 2)
                                else:
                                    with self.assertRaises(github_ops.GithubError):
                                        dell_mr_history_publish.adopt_or_create_history(
                                            github_ops, Path("."), "org/repo", state, exported
                                        )
                                    self.assertEqual(edit_calls, [])


if __name__ == "__main__":
    unittest.main()
