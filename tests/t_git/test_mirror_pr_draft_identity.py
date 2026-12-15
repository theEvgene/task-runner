"""Validate set-draft responses against the requested MR."""

import unittest

if __package__:
    from . import test_mirror_pr_more_identity as identity
else:
    import test_mirror_pr_more_identity as identity


class DraftIdentityTests(identity.AdapterIdentityCase):
    # -- set_gitlab_mr_draft ---------------------------------------------
    def test_set_draft_success_uses_canonical_url_and_flag(self) -> None:
        for draft in (True, False):
            with self.subTest(draft=draft):
                adapter, runner = self.case(f"set-ok-{draft}")
                self.assertIsNone(
                    adapter.set_gitlab_mr_draft(identity.MR_URL, draft=draft))
                self.assertEqual(runner.set_draft_calls, 1)
                commands = runner.gitlab_commands()
                self.assertEqual([name for name, _ in commands], ["set-draft"])
                argv = commands[0][1]
                self.assertEqual(argv[argv.index("--url") + 1], identity.MR_URL)
                self.assertIn("--draft" if draft else "--ready", argv)

    def test_set_draft_rejects_invalid_input_url_before_provider(self) -> None:
        for label, url in (
            ("other-project", identity.OTHER_PROJECT_URL),
            ("other-host", identity.OTHER_HOST_URL),
            ("invalid", "not-a-url"),
            ("empty", ""),
            ("missing", None),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("set-input-" + label)
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", identity.EXIT_CONFLICT,
                    adapter.set_gitlab_mr_draft, url, draft=True)
                self.assertEqual(runner.set_draft_calls, 0)
                self.assertEqual(runner.gitlab_commands(), [])

    def test_set_draft_rejects_bad_payload_identity_head_draft_branch(self) -> None:
        def put_mr(key: str, value: object):
            return lambda payload, argv: payload["mr"].__setitem__(key, value)

        cases = (
            ("mr-missing", lambda payload, argv: payload.pop("mr", None)),
            ("ok-false", lambda payload, argv: payload.update(ok=False)),
            ("draft-flipped", put_mr("draft", False)),
            ("payload-url-other",
             lambda payload, argv: payload.update(mr_url=identity.OTHER_MR_URL)),
            ("payload-url-missing",
             lambda payload, argv: payload.pop("mr_url", None)),
            ("snapshot-url-other", put_mr("url", identity.OTHER_MR_URL)),
            ("snapshot-url-missing",
             lambda payload, argv: payload["mr"].pop("url", None)),
            ("iid-other", put_mr("iid", 99)),
            ("state-merged", put_mr("state", "merged")),
            ("state-missing", put_mr("state", None)),
            ("head-missing", put_mr("sha", None)),
            ("head-short", put_mr("sha", "abc123")),
            ("head-nonhex", put_mr("sha", "g" * 40)),
            ("source-empty", put_mr("source_branch", "")),
            ("target-empty", put_mr("target_branch", "")),
            ("source-missing",
             lambda payload, argv: payload["mr"].pop("source_branch", None)),
            ("target-missing",
             lambda payload, argv: payload["mr"].pop("target_branch", None)),
            ("source-wrong-type", put_mr("source_branch", 1)),
            ("target-wrong-type", put_mr("target_branch", 1)),
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                adapter, runner = self.case("set-bad-" + label)
                runner.set_draft_hook = (
                    lambda payload, argv, mutate=mutate:
                    mutate(payload, argv))
                self.assert_error(
                    "mirror-pr-write-unknown", identity.EXIT_UNKNOWN,
                    adapter.set_gitlab_mr_draft, identity.MR_URL, draft=True)
                self.assertEqual(runner.set_draft_calls, 1)

    def test_set_draft_rejects_non_boolean_payload_draft(self) -> None:
        for label, draft, value in (
            ("truthy-string", True, "yes"),
            ("truthy-int", True, 1),
            ("falsy-int", False, 0),
            ("missing", True, None),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("set-raw-" + label)
                runner.set_draft_hook = (
                    lambda payload, argv, value=value:
                    payload["mr"].__setitem__("draft", value))
                self.assert_error(
                    "mirror-pr-write-unknown", identity.EXIT_UNKNOWN,
                    adapter.set_gitlab_mr_draft, identity.MR_URL, draft=draft)


if __name__ == "__main__":
    unittest.main()
