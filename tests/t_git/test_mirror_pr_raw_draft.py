"""Raw GitLab draft flags must survive real overview through the adapter."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "scripts", Path(__file__).resolve().parent,
             ROOT / "tests" / "t_gitlab"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from gitlab_fakes import FakeGitLab, run_cli  # noqa: E402
from t_git.errors import EXIT_CONFLICT, TGitError  # noqa: E402
from test_mirror_pr_adapter_support import (  # noqa: E402
    BASE, HEAD, MR_URL, START, AdapterFixture, FakeProviderRunner,
)

MISSING = object()
MR_KEY = ("group%2Fapp", "7")


class RealOverviewRunner(FakeProviderRunner):
    """Run the real t-gitlab overview reader behind adapter calls."""

    def __init__(self, fixture: AdapterFixture, draft: object) -> None:
        super().__init__(fixture)
        self.raw_draft = draft

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        parts = [str(part) for part in argv]
        if (len(parts) > 2 and Path(parts[1]).name == "t-gitlab.py"
                and parts[2] == "overview"):
            self.overview_calls += 1
            self.trace.append(parts)
            url = parts[parts.index("--url") + 1]
            fake = FakeGitLab()
            fake.add_mr(MR_KEY, self.head)
            mr = fake.mrs[MR_KEY]
            mr.update({
                "web_url": url,
                "title": self.title,
                "state": self.state,
                "source_branch": self.source_branch,
                "target_branch": self.target_branch,
                "sha": self.head,
            })
            if self.raw_draft is MISSING:
                mr.pop("draft")
            else:
                mr["draft"] = self.raw_draft
            fake.pipelines[MR_KEY] = [
                {"id": 55, "sha": self.head, "status": "success"}]
            fake.details[55] = {
                "id": 55, "sha": self.head, "status": "success",
                "web_url": "https://gitlab.example/group/app/-/pipelines/55"}
            fake.jobs[55] = []
            with tempfile.TemporaryDirectory() as tmp:
                code, payload = run_cli(
                    ["overview", "--url", url, "--state-dir", tmp,
                     "--log-file", str(Path(tmp) / "overview.jsonl")],
                    client=fake)
            return code, json.dumps(payload), ""
        return super().__call__(argv)


class RawDraftIdentityTests(unittest.TestCase):
    def _adapter(self, draft: object):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture = AdapterFixture(Path(temp.name))
        runner = RealOverviewRunner(fixture, draft)
        return fixture.adapter(runner, gitlab_mr_url=MR_URL), runner

    def _assert_rejected(self, draft: object) -> None:
        adapter, runner = self._adapter(draft)
        with self.assertRaises(TGitError) as caught:
            adapter.find_gitlab_mr("feature/topic", "master")
        self.assertEqual(caught.exception.code,
                         "mirror-pr-mr-identity-mismatch")
        self.assertEqual(caught.exception.exit_code, EXIT_CONFLICT)
        self.assertEqual(runner.overview_calls, 1)

    def test_missing_raw_draft_is_rejected(self) -> None:
        self._assert_rejected(MISSING)

    def test_null_raw_draft_is_rejected(self) -> None:
        self._assert_rejected(None)

    def test_malformed_raw_draft_is_rejected(self) -> None:
        for label, value in (
            ("truthy-string", "true"),
            ("falsy-string", "false"),
            ("truthy-int", 1),
            ("falsy-int", 0),
            ("list", []),
            ("dict", {}),
        ):
            with self.subTest(label=label):
                self._assert_rejected(value)

    def test_valid_boolean_draft_control_roundtrips(self) -> None:
        for draft in (True, False):
            with self.subTest(draft=draft):
                adapter, runner = self._adapter(draft)
                result = adapter.find_gitlab_mr("feature/topic", "master")
                self.assertIs(result["draft"], draft)
                self.assertEqual(result["url"], MR_URL)
                self.assertEqual(result["head_sha"], HEAD)
                self.assertEqual(result["base_sha"], BASE)
                self.assertEqual(result["start_sha"], START)
                self.assertEqual(runner.overview_calls, 1)


if __name__ == "__main__":
    unittest.main()
