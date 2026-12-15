"""Offline identity/head/draft/branch regression tests for the real adapter.

These tests exercise the production mirror-pr adapter through the fixture
provider runner: configuration validation, route snapshots, MR identity
checks, readback validation and write-result validation all run as shipped.
Only external provider commands are doubled.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.errors import EXIT_CONFLICT, EXIT_UNKNOWN, TGitError  # noqa: E402

from test_mirror_pr_adapter_support import (  # noqa: E402
    BASE,
    HEAD,
    MR_URL,
    START,
    AdapterFixture,
    FakeProviderRunner,
)

OTHER_MR_URL = "https://gitlab.example/group/app/-/merge_requests/99"
OTHER_PROJECT_URL = "https://gitlab.example/other/app/-/merge_requests/7"
OTHER_HOST_URL = "https://other.example/group/app/-/merge_requests/7"
DRIFTED = "d" * 40


class MirrorPrMoreIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self, name: str, **config: object) -> tuple[object, FakeProviderRunner]:
        root = self.root / name
        root.mkdir(parents=True)
        fixture = AdapterFixture(root)
        runner = FakeProviderRunner(fixture)
        adapter = fixture.adapter(runner, **config)
        return adapter, runner

    def assert_error(self, expected_code: str, expected_exit: int,
                     call, *args, **kwargs) -> TGitError:
        with self.assertRaises(TGitError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, expected_code)
        self.assertEqual(caught.exception.exit_code, expected_exit)
        return caught.exception

    # -- find_gitlab_mr --------------------------------------------------
    def test_find_configured_mr_returns_actual_observation(self) -> None:
        for draft in (True, False):
            with self.subTest(draft=draft):
                adapter, runner = self.case(
                    f"find-config-{draft}", gitlab_mr_url=MR_URL)
                runner.title = "Actual mirror MR"
                runner.draft = draft
                runner.head = HEAD.upper()
                result = adapter.find_gitlab_mr("feature/topic", "master")
                self.assertEqual(result, {
                    "url": MR_URL,
                    "draft": draft,
                    "title": "Actual mirror MR",
                    "source_branch": "feature/topic",
                    "target_branch": "master",
                    "head_sha": HEAD,
                    "base_sha": BASE,
                    "start_sha": START,
                })
                self.assertEqual(
                    [name for name, _ in runner.gitlab_commands()],
                    ["overview", "diff"])

    def test_find_via_resume_validates_resumed_identity(self) -> None:
        adapter, runner = self.case("find-resume")
        runner.resume_mr = {"url": MR_URL}
        result = adapter.find_gitlab_mr("feature/topic", "master")
        self.assertIsNotNone(result)
        self.assertEqual(result["url"], MR_URL)
        self.assertEqual(
            [name for name, _ in runner.gitlab_commands()],
            ["resume", "overview", "diff"])

        for label, resume_mr, expected_exit in (
            ("other-host", {"url": OTHER_HOST_URL}, EXIT_CONFLICT),
            ("other-project", {"url": OTHER_PROJECT_URL}, EXIT_CONFLICT),
            ("invalid-url", {"url": "not-a-url"}, EXIT_CONFLICT),
            ("empty-url", {"url": ""}, EXIT_CONFLICT),
            ("missing-url", {}, EXIT_UNKNOWN),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("find-resume-" + label)
                runner.resume_mr = resume_mr
                code = ("mirror-pr-gitlab-mr-lookup-unavailable"
                        if label == "missing-url"
                        else "mirror-pr-mr-identity-mismatch")
                self.assert_error(
                    code, expected_exit,
                    adapter.find_gitlab_mr, "feature/topic", "master")
                self.assertEqual(runner.overview_calls, 0)

    def test_find_resume_absent_and_unavailable_do_not_read_mr(self) -> None:
        adapter, runner = self.case("find-absent")
        self.assertIsNone(adapter.find_gitlab_mr("feature/topic", "master"))
        self.assertEqual(runner.gitlab_commands()[0][0], "resume")
        self.assertEqual(len(runner.gitlab_commands()), 1)
        self.assertEqual(runner.overview_calls, 0)

        adapter, runner = self.case("find-unavailable")
        runner.resume_error = "bridge_timeout"
        self.assert_error(
            "mirror-pr-gitlab-mr-lookup-unavailable", EXIT_UNKNOWN,
            adapter.find_gitlab_mr, "feature/topic", "master")
        self.assertEqual(len(runner.gitlab_commands()), 1)
        self.assertEqual(runner.overview_calls, 0)

    def test_find_rejects_readback_identity_mismatches(self) -> None:
        def pop(key: str):
            return lambda payload: payload.pop(key, None)

        def set_value(path: tuple, value: object, *, pop: bool = False):
            def mutate(payload: dict) -> None:
                target = payload
                for key in path[:-1]:
                    target = target[key]
                if pop:
                    target.pop(path[-1], None)
                else:
                    target[path[-1]] = value
            return mutate

        cases = (
            ("overview-no-url", "overview", pop("mr_url")),
            ("overview-other-mr-url", "overview",
             set_value(("mr_url",), OTHER_MR_URL)),
            ("overview-other-project-url", "overview",
             set_value(("mr_url",), OTHER_PROJECT_URL)),
            ("overview-no-mr", "overview", set_value(("mr",), None)),
            ("overview-other-iid", "overview", set_value(("mr", "iid"), 99)),
            ("diff-no-url", "diff", pop("mr_url")),
            ("diff-other-mr-url", "diff", set_value(("mr_url",), OTHER_MR_URL)),
            ("diff-other-project-url", "diff",
             set_value(("mr_url",), OTHER_PROJECT_URL)),
        )
        for label, command, mutate in cases:
            with self.subTest(label=label):
                adapter, runner = self.case(
                    "find-id-" + label, gitlab_mr_url=MR_URL)
                hook = lambda payload, call, mutate=mutate: mutate(payload)
                if command == "overview":
                    runner.overview_hook = hook
                else:
                    runner.diff_hook = hook
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.find_gitlab_mr, "feature/topic", "master")

    def test_find_rejects_readback_branch_and_state_mismatches(self) -> None:
        cases = (
            ("source-branch", ("source_branch",), "other"),
            ("target-branch", ("target_branch",), "other"),
            ("source-missing", ("source_branch",), None),
            ("target-missing", ("target_branch",), None),
            ("state-merged", ("state",), "merged"),
            ("state-closed", ("state",), "closed"),
            ("state-empty", ("state",), ""),
        )
        for label, path, value in cases:
            with self.subTest(label=label):
                adapter, runner = self.case(
                    "find-branch-" + label, gitlab_mr_url=MR_URL)

                def mutate(payload: dict, path=path, value=value) -> None:
                    payload["mr"][path[0]] = value

                runner.overview_hook = (
                    lambda payload, call, mutate=mutate: mutate(payload))
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.find_gitlab_mr, "feature/topic", "master")

    def test_find_rejects_unproven_head_and_diff_refs(self) -> None:
        cases = (
            ("overview-head-missing", "overview",
             lambda payload: payload["mr"].pop("sha", None)),
            ("overview-head-short", "overview",
             lambda payload: payload["mr"].update(sha="abc123")),
            ("diff-head-drift", "diff",
             lambda payload: payload.update(sha=DRIFTED)),
            ("diff-base-missing", "diff",
             lambda payload: payload["diff_refs"].pop("base_sha", None)),
            ("diff-start-invalid", "diff",
             lambda payload: payload["diff_refs"].update(start_sha="xyz")),
        )
        for label, command, mutate in cases:
            with self.subTest(label=label):
                adapter, runner = self.case(
                    "find-head-" + label, gitlab_mr_url=MR_URL)
                hook = lambda payload, call, mutate=mutate: mutate(payload)
                if command == "overview":
                    runner.overview_hook = hook
                else:
                    runner.diff_hook = hook
                self.assert_error(
                    "mirror-pr-mr-invalid", EXIT_UNKNOWN,
                    adapter.find_gitlab_mr, "feature/topic", "master")

    def test_find_rejects_non_boolean_draft_flags(self) -> None:
        for label, value in (
            ("missing", None),
            ("string-true", "true"),
            ("integer-one", 1),
            ("string-false", "false"),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case(
                    "find-draft-" + label, gitlab_mr_url=MR_URL)
                runner.overview_hook = (
                    lambda payload, call, value=value:
                    payload["mr"].__setitem__("draft", value))
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.find_gitlab_mr, "feature/topic", "master")

    # -- create_gitlab_mr ------------------------------------------------
    def test_create_returns_verified_readback_for_draft_and_ready(self) -> None:
        for draft in (True, False):
            with self.subTest(draft=draft):
                adapter, runner = self.case(f"create-ok-{draft}")
                runner.draft = draft
                result = adapter.create_gitlab_mr(
                    source_branch="feature/topic",
                    target_branch="master",
                    expected_sha=HEAD,
                    title="Requested title",
                    description="Requested body",
                    draft=draft,
                )
                self.assertEqual(result["url"], MR_URL)
                self.assertIs(result["draft"], draft)
                self.assertEqual(result["source_branch"], "feature/topic")
                self.assertEqual(result["target_branch"], "master")
                self.assertEqual(result["head_sha"], HEAD)
                self.assertEqual(result["base_sha"], BASE)
                self.assertEqual(result["start_sha"], START)
                commands = runner.gitlab_commands()
                self.assertEqual(
                    [name for name, _ in commands],
                    ["create-mr", "overview", "diff"])
                create_args = commands[0][1]
                self.assertIn("--draft" if draft else "--ready", create_args)
                self.assertEqual(
                    create_args[create_args.index("--expected-sha") + 1], HEAD)
                self.assertEqual(
                    create_args[create_args.index("--source-branch") + 1],
                    "feature/topic")
                self.assertEqual(
                    create_args[create_args.index("--target-branch") + 1],
                    "master")

    def test_create_rejects_invalid_created_payload(self) -> None:
        def pop(parent: str, key: str):
            return lambda payload, argv: payload[parent].pop(key, None)

        def put(parent: str | None, key: str, value: object):
            def mutate(payload: dict, argv: list[str]) -> None:
                target = payload if parent is None else payload[parent]
                target[key] = value
            return mutate

        cases = (
            ("mr-url-foreign", put("mr", "url", OTHER_HOST_URL)),
            ("mr-url-other", put("mr", "url", OTHER_MR_URL)),
            ("payload-url-other", put(None, "mr_url", OTHER_MR_URL)),
            ("payload-url-missing", lambda payload, argv:
             payload.pop("mr_url", None)),
            ("iid-other", put("mr", "iid", 99)),
            ("iid-missing", pop("mr", "iid")),
            ("source-branch-other", put("mr", "source_branch", "other")),
            ("target-branch-other", put("mr", "target_branch", "other")),
            ("source-branch-missing", pop("mr", "source_branch")),
            ("target-branch-missing", pop("mr", "target_branch")),
            ("head-drift", put("mr", "sha", DRIFTED)),
            ("head-short", put("mr", "sha", "abc123")),
            ("head-missing", pop("mr", "sha")),
            ("draft-false", put("mr", "draft", False)),
            ("state-merged", put("mr", "state", "merged")),
            ("state-closed", put("mr", "state", "closed")),
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                adapter, runner = self.case("create-id-" + label)
                runner.create_hook = (
                    lambda payload, argv, mutate=mutate:
                    mutate(payload, argv))
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.create_gitlab_mr,
                    source_branch="feature/topic", target_branch="master",
                    expected_sha=HEAD, title="Title", description="Body",
                    draft=True)
                self.assertEqual(runner.create_calls, 1)

    def test_create_rejects_non_boolean_created_and_readback_draft(self) -> None:
        for label, draft, value in (
            ("payload-truthy-string", True, "yes"),
            ("payload-truthy-int", True, 1),
            ("payload-falsy-int", False, 0),
            ("payload-missing", True, None),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("create-raw-" + label)
                runner.draft = draft
                runner.create_hook = (
                    lambda payload, argv, value=value:
                    payload["mr"].__setitem__("draft", value))
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.create_gitlab_mr,
                    source_branch="feature/topic", target_branch="master",
                    expected_sha=HEAD, title="Title", description="Body",
                    draft=draft)

        for label, value in (
            ("readback-string", "yes"),
            ("readback-int", 1),
            ("readback-missing", None),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("create-readback-raw-" + label)
                runner.overview_hook = (
                    lambda payload, call, value=value:
                    payload["mr"].__setitem__("draft", value))
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
                    adapter.create_gitlab_mr,
                    source_branch="feature/topic", target_branch="master",
                    expected_sha=HEAD, title="Title", description="Body",
                    draft=True)

    def test_create_rejects_readback_identity_head_draft_branch(self) -> None:
        def overview_put(key: str, value: object):
            return lambda payload: payload["mr"].__setitem__(key, value)

        cases = (
            ("readback-other-url", "overview",
             lambda payload: payload.__setitem__("mr_url", OTHER_MR_URL),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-other-iid", "overview",
             lambda payload: payload["mr"].__setitem__("iid", 99),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-source", "overview",
             overview_put("source_branch", "other"),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-target", "overview",
             overview_put("target_branch", "other"),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-state", "overview",
             overview_put("state", "closed"),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-draft", "overview",
             overview_put("draft", False),
             "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT),
            ("readback-base", "diff",
             lambda payload: payload["diff_refs"].__setitem__("base_sha", ""),
             "mirror-pr-mr-invalid", EXIT_UNKNOWN),
            ("readback-start", "diff",
             lambda payload: payload["diff_refs"].__setitem__("start_sha", "x"),
             "mirror-pr-mr-invalid", EXIT_UNKNOWN),
        )
        for label, command, mutate, expected_code, expected_exit in cases:
            with self.subTest(label=label):
                adapter, runner = self.case("create-readback-" + label)
                hook = lambda payload, call, mutate=mutate: mutate(payload)
                if command == "overview":
                    runner.overview_hook = hook
                else:
                    runner.diff_hook = hook
                self.assert_error(
                    expected_code, expected_exit,
                    adapter.create_gitlab_mr,
                    source_branch="feature/topic", target_branch="master",
                    expected_sha=HEAD, title="Title", description="Body",
                    draft=True)

        adapter, runner = self.case("create-readback-head-drift")
        runner.head = DRIFTED
        self.assert_error(
            "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
            adapter.create_gitlab_mr,
            source_branch="feature/topic", target_branch="master",
            expected_sha=HEAD, title="Title", description="Body",
            draft=True)

    def test_create_failure_payload_is_reported_as_create_failed(self) -> None:
        for label, mutate in (
            ("error-exit", lambda payload, argv: payload.update(ok=False)),
            ("missing-mr", lambda payload, argv: payload.pop("mr", None)),
            ("missing-url", lambda payload, argv: payload["mr"].pop("url", None)),
            ("nonstring-url", lambda payload, argv: payload["mr"].update(url=1)),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("create-fail-" + label)
                runner.create_hook = lambda payload, argv, mutate=mutate: mutate(
                    payload, argv)
                self.assert_error(
                    "mirror-pr-mr-create-failed", EXIT_UNKNOWN,
                    adapter.create_gitlab_mr,
                    source_branch="feature/topic", target_branch="master",
                    expected_sha=HEAD, title="Title", description="Body",
                    draft=True)

    # -- set_gitlab_mr_draft ---------------------------------------------
    def test_set_draft_success_uses_canonical_url_and_flag(self) -> None:
        for draft in (True, False):
            with self.subTest(draft=draft):
                adapter, runner = self.case(f"set-ok-{draft}")
                self.assertIsNone(
                    adapter.set_gitlab_mr_draft(MR_URL, draft=draft))
                self.assertEqual(runner.set_draft_calls, 1)
                commands = runner.gitlab_commands()
                self.assertEqual([name for name, _ in commands], ["set-draft"])
                argv = commands[0][1]
                self.assertEqual(argv[argv.index("--url") + 1], MR_URL)
                self.assertIn("--draft" if draft else "--ready", argv)

    def test_set_draft_rejects_invalid_input_url_before_provider(self) -> None:
        for label, url in (
            ("other-project", OTHER_PROJECT_URL),
            ("other-host", OTHER_HOST_URL),
            ("invalid", "not-a-url"),
            ("empty", ""),
            ("missing", None),
        ):
            with self.subTest(label=label):
                adapter, runner = self.case("set-input-" + label)
                self.assert_error(
                    "mirror-pr-mr-identity-mismatch", EXIT_CONFLICT,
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
             lambda payload, argv: payload.update(mr_url=OTHER_MR_URL)),
            ("payload-url-missing",
             lambda payload, argv: payload.pop("mr_url", None)),
            ("snapshot-url-other", put_mr("url", OTHER_MR_URL)),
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
                    "mirror-pr-write-unknown", EXIT_UNKNOWN,
                    adapter.set_gitlab_mr_draft, MR_URL, draft=True)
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
                    "mirror-pr-write-unknown", EXIT_UNKNOWN,
                    adapter.set_gitlab_mr_draft, MR_URL, draft=draft)


if __name__ == "__main__":
    unittest.main()
