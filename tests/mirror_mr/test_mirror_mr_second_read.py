"""Parameterized regression tests for second-read PR identity checks."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "mirror_mr"
TESTS_DIR = Path(__file__).resolve().parent

SPEC = importlib.util.spec_from_file_location(
    "production_mirror_github_ops_second_read", SCRIPTS_DIR / "github_ops.py"
)
assert SPEC is not None and SPEC.loader is not None
github_ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(github_ops)

with mock.patch.object(sys, "path", [str(SCRIPTS_DIR), str(TESTS_DIR), *sys.path]):
    import dell_mirror_publish  # noqa: E402
    import dell_mr_history_publish  # noqa: E402
    import test_mirror_mr_metadata_encoding  # noqa: E402


class TestSecondReadIdentityGuard(unittest.TestCase):
    def test_second_read_mismatch_aborts_before_edit_and_unchanged_succeeds(self) -> None:
        cases = test_mirror_mr_metadata_encoding.TestPublishMetadataSync()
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
                        expected_title = state["title"]
                        expected_body = (
                            f"Mirror of {state['mrUrl']}\n\n"
                            f"Source: {state['sourceBranch']}@{state['sourceSha']}\n"
                            f"Target: {state['targetBranch']}@{state['targetSha']}\n\n"
                            f"{state['description']}"
                        ).strip() + "\n"
                    else:
                        state, exported, first_pr = cases._history_case(drift=True)
                        expected_title = dell_mr_history_publish.history_title(state)
                        expected_body = dell_mr_history_publish.history_body(state, exported)

                    second_pr = dict(first_pr, **patch)
                    if mode == "history" and label == "marker":
                        second_pr["body"] = (
                            "Review copy of https://gitlab.example/group/repo/-/merge_requests/999 "
                            "(merged, historical).\n\nstale\n"
                        )

                    view_responses = [dict(first_pr), dict(second_pr)]
                    if label == "unchanged":
                        updated_pr = dict(second_pr, title=expected_title, body=expected_body)
                        view_responses.extend([updated_pr, dict(updated_pr)])

                    view_calls = 0
                    edit_calls: list[tuple[str, ...]] = []

                    def fake_gh(*args: str, input_text: str | None = None) -> str:
                        nonlocal view_calls
                        if args[:2] == ("pr", "list"):
                            return json.dumps([first_pr])
                        if args[:2] == ("pr", "view"):
                            view_calls += 1
                            return json.dumps(view_responses.pop(0))
                        if args[:2] == ("pr", "edit"):
                            edit_calls.append(args)
                            return ""
                        raise AssertionError(f"unexpected gh call: {args!r}")

                    refs = {
                        first_pr["headRefName"]: first_pr["headRefOid"].lower(),
                        first_pr["baseRefName"]: first_pr["baseRefOid"].lower(),
                    }

                    def run_publish() -> dict[str, object]:
                        if mode == "open":
                            return dell_mirror_publish.adopt_or_create(
                                github_ops, Path("."), "org/repo", state
                            )
                        assert exported is not None
                        with mock.patch.object(
                            dell_mr_history_publish,
                            "diff_digest",
                            return_value=(exported["authoritativeDigest"], exported["authoritativeFiles"]),
                        ):
                            return dell_mr_history_publish.adopt_or_create_history(
                                github_ops, Path("."), "org/repo", state, exported
                            )

                    with (
                        mock.patch.object(github_ops, "_gh", side_effect=fake_gh),
                        mock.patch.object(github_ops, "mirror_refs", return_value=refs),
                    ):
                        if label == "unchanged":
                            result = run_publish()
                            self.assertTrue(result.get("reconciled"))
                            self.assertEqual(view_calls, 4)
                            self.assertEqual(len(edit_calls), 2)
                        else:
                            with self.assertRaises(dell_mirror_publish.Stop) as ctx:
                                run_publish()
                            self.assertEqual(ctx.exception.reason, "pr-conflict")
                            self.assertEqual(view_calls, 2)
                            self.assertEqual(edit_calls, [])


if __name__ == "__main__":
    unittest.main()
