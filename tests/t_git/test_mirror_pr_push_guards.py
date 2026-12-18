"""Offline regression tests for mirror-pr push-destination and PR metadata guards."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from t_git.errors import EXIT_CONFLICT, TGitError  # noqa: E402

from test_mirror_pr_adapter_support import (  # noqa: E402
    GITHUB_REPO,
    AdapterFixture,
    FakeProviderRunner,
)


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "author@example.invalid",
        "GIT_AUTHOR_DATE": "1700000000 +0000",
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.invalid",
        "GIT_COMMITTER_DATE": "1700000000 +0000",
    })
    return env


ENV = _env()


def git(cwd: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
         "-c", f"core.hooksPath={os.devnull}", "-C", str(cwd), *args],
        capture_output=True, env=ENV, check=False)
    return (proc.returncode, proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


def git_ok(cwd: Path, *args: str) -> str:
    code, out, err = git(cwd, *args)
    if code != 0:
        raise AssertionError(f"git {args} failed ({code}): {err or out}")
    return out.strip()


def commit(cwd: Path, name: str, content: str, message: str) -> str:
    (cwd / name).write_bytes(content.encode("utf-8"))
    git_ok(cwd, "add", "--", name)
    git_ok(cwd, "commit", "--quiet", "-m", message)
    return git_ok(cwd, "rev-parse", "HEAD")


def init_repo(path: Path, branch: str = "master") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_ok(path, "init", "--quiet", "-b", branch)


def bare_with_branch(root: Path, name: str, source: Path, sha: str,
                     branch: str) -> Path:
    peer = root / name
    git_ok(root, "init", "--bare", "--quiet", str(peer))
    git_ok(source, "push", "--quiet", str(peer),
           f"{sha}:refs/heads/{branch}")
    return peer


def peer_sha(peer: Path, branch: str) -> str:
    return git_ok(peer, "rev-parse", f"refs/heads/{branch}")


class RealGitRunner:
    """Runs local Git for real; provider CLI commands use the fake runner."""

    def __init__(self, fake: FakeProviderRunner) -> None:
        self.fake = fake
        self.trace: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        parts = [str(part) for part in argv]
        self.trace.append(parts)
        if parts and parts[0] == "git":
            proc = subprocess.run(parts, capture_output=True, env=ENV,
                                  check=False)
            return (proc.returncode,
                    proc.stdout.decode("utf-8", "replace"),
                    proc.stderr.decode("utf-8", "replace"))
        return self.fake(parts)


class FakeApi:
    def __init__(self, values: list[str]) -> None:
        self.values = list(values)

    def ref_sha(self, branch: str) -> str:
        return self.values.pop(0)


class PushDestinationBaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.counter = 0

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self):
        self.counter += 1
        root = self.root / f"case-{self.counter}"
        root.mkdir(parents=True)
        fixture = AdapterFixture(root)
        init_repo(fixture.repo)
        old = commit(fixture.repo, "base.txt", "base\n", "base")
        upstream = root / "upstream"
        proc = subprocess.run(
            ["git", "clone", "--quiet", str(fixture.repo), str(upstream)],
            capture_output=True, env=ENV, check=False)
        if proc.returncode != 0:
            self.fail(f"clone failed: {proc.stderr.decode('utf-8', 'replace')}")
        new = commit(upstream, "new.txt", "new\n", "advance master")
        expected = bare_with_branch(
            root, "peer-expected.git", fixture.repo, old, "master")
        other = bare_with_branch(
            root, "peer-other.git", fixture.repo, old, "master")
        fake = FakeProviderRunner(fixture)
        runner = RealGitRunner(fake)
        adapter = fixture.adapter(runner)
        adapter.github_url = expected.resolve().as_posix()

        @contextlib.contextmanager
        def signed(branch: str):
            yield SimpleNamespace(tip=new, repo=upstream)

        return SimpleNamespace(
            root=root, fixture=fixture, old=old, new=new,
            expected=expected, other=other, adapter=adapter,
            runner=runner, signed=signed)

    def sync(self, case):
        with patch.object(case.adapter, "_signed_branch", case.signed), \
                patch.object(case.adapter, "api", FakeApi([case.old, case.new])):
            case.adapter.sync_github_base(
                expected_sha=case.new, observed_old_sha=case.old)

    def assert_base_refused(self, case, reason: str):
        with self.assertRaises(TGitError) as caught:
            self.sync(case)
        error = caught.exception
        self.assertEqual(error.code, "mirror-pr-push-destination-unproven")
        self.assertEqual(error.exit_code, EXIT_CONFLICT)
        self.assertEqual(error.details, {"reason": reason, "remote": "mirrorpr"})
        self.assertEqual(peer_sha(case.expected, "master"), case.old)
        self.assertEqual(peer_sha(case.other, "master"), case.old)

    def test_base_sync_rejects_pushurl_mismatch(self):
        case = self.case()
        git_ok(case.fixture.repo, "config", "remote.mirrorpr.pushurl",
               case.other.resolve().as_posix())
        self.assert_base_refused(case, "pushurl-unproven")

    def test_base_sync_rejects_configured_url_mismatch_or_multiple(self):
        case = self.case()
        git_ok(case.fixture.repo, "config", "remote.mirrorpr.url",
               case.other.resolve().as_posix())
        self.assert_base_refused(case, "url-unproven")

    def test_base_sync_rejects_url_redirect_rules(self):
        for key in ("insteadOf", "pushInsteadOf"):
            with self.subTest(rule=key):
                case = self.case()
                git_ok(case.fixture.repo, "config",
                       f"url.https://evil.example/.{key}",
                       case.root.resolve().as_posix())
                self.assert_base_refused(case, "url-redirect")

    def test_base_sync_pushes_only_when_sole_injected_url_matches(self):
        case = self.case()
        self.sync(case)
        self.assertEqual(peer_sha(case.expected, "master"), case.new)
        self.assertEqual(peer_sha(case.other, "master"), case.old)


class PushDestinationFeatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.counter = 0

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self):
        self.counter += 1
        root = self.root / f"case-{self.counter}"
        root.mkdir(parents=True)
        fixture = AdapterFixture(root)
        workspace = root / "workspace"
        init_repo(workspace, "feature/topic")
        old = commit(workspace, "feature.txt", "old\n", "old feature")
        new = commit(workspace, "feature.txt", "new\n", "new feature")
        tree = git_ok(workspace, "rev-parse", f"{new}^{{tree}}")
        expected = bare_with_branch(
            root, "peer-expected.git", workspace, old, "feature/topic")
        other = bare_with_branch(
            root, "peer-other.git", workspace, old, "feature/topic")
        fake = FakeProviderRunner(fixture)
        runner = RealGitRunner(fake)
        adapter = fixture.adapter(runner)
        adapter.github_url = expected.resolve().as_posix()
        plan = {"workspace": str(workspace), "new_tree_sha": tree}
        return SimpleNamespace(
            root=root, fixture=fixture, workspace=workspace, old=old, new=new,
            expected=expected, other=other, adapter=adapter, runner=runner,
            plan=plan)

    def push(self, case):
        case.adapter.push_github_feature(
            "feature/topic", case.old, case.new, plan=case.plan)

    def assert_feature_refused(self, case, reason: str):
        with self.assertRaises(TGitError) as caught:
            self.push(case)
        error = caught.exception
        self.assertEqual(error.code, "mirror-pr-push-destination-unproven")
        self.assertEqual(error.exit_code, EXIT_CONFLICT)
        self.assertEqual(error.details, {"reason": reason, "remote": "mirror"})
        self.assertEqual(peer_sha(case.expected, "feature/topic"), case.old)
        self.assertEqual(peer_sha(case.other, "feature/topic"), case.old)

    def test_feature_push_rejects_pushurl_mismatch(self):
        case = self.case()
        git_ok(case.workspace, "remote", "add", "mirror",
               case.expected.resolve().as_posix())
        git_ok(case.workspace, "config", "remote.mirror.pushurl",
               case.other.resolve().as_posix())
        self.assert_feature_refused(case, "pushurl-unproven")

    def test_feature_push_rejects_url_mismatch(self):
        case = self.case()
        git_ok(case.workspace, "remote", "add", "mirror",
               case.other.resolve().as_posix())
        self.assert_feature_refused(case, "url-unproven")

    def test_feature_push_rejects_multiple_urls(self):
        case = self.case()
        git_ok(case.workspace, "remote", "add", "mirror",
               case.expected.resolve().as_posix())
        git_ok(case.workspace, "config", "--add", "remote.mirror.url",
               case.other.resolve().as_posix())
        self.assert_feature_refused(case, "url-unproven")

    def test_feature_push_rejects_url_redirect_rules(self):
        for key in ("insteadOf", "pushInsteadOf"):
            with self.subTest(rule=key):
                case = self.case()
                git_ok(case.workspace, "remote", "add", "mirror",
                       case.expected.resolve().as_posix())
                git_ok(case.workspace, "config",
                       f"url.https://evil.example/.{key}",
                       case.root.resolve().as_posix())
                self.assert_feature_refused(case, "url-redirect")

    def test_feature_push_pushes_only_when_sole_url_matches(self):
        case = self.case()
        self.push(case)
        self.assertEqual(peer_sha(case.expected, "feature/topic"), case.new)
        self.assertEqual(peer_sha(case.other, "feature/topic"), case.old)


class ReadPrMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.counter = 0

    def tearDown(self) -> None:
        self.temp.cleanup()

    def case(self):
        self.counter += 1
        root = self.root / f"case-{self.counter}"
        root.mkdir(parents=True)
        fixture = AdapterFixture(root)
        runner = FakeProviderRunner(fixture)
        adapter = fixture.adapter(runner)
        return fixture, runner, adapter

    def test_matching_rest_head_metadata_is_accepted(self):
        fixture, runner, adapter = self.case()
        self.assertEqual(runner.pull_head_repo, GITHUB_REPO)
        result = adapter.read_pr()
        self.assertEqual(result["source_branch"], "feature/topic")
        self.assertEqual(result["head_sha"], runner.github_head)
        self.assertEqual(result["merge_base_sha"], runner.github_base)
        for parts in runner.trace:
            if parts and parts[0] == "git":
                self.assertNotIn("push", parts)

    def test_rest_head_metadata_mismatch_is_refused_before_git_reads(self):
        cases = {
            "fork-repo": ("pull_head_repo", "other/fork", ["head.repo"]),
            "wrong-ref": ("pull_head_ref", "other/branch", ["head.ref"]),
            "wrong-sha": ("pull_head_sha", "d" * 40, ["head.sha"]),
        }
        for name, (attr, value, fields) in cases.items():
            with self.subTest(name=name):
                fixture, runner, adapter = self.case()
                setattr(runner, attr, value)
                with self.assertRaises(TGitError) as caught:
                    adapter.read_pr()
                error = caught.exception
                self.assertEqual(error.code, "mirror-pr-pr-unreadable")
                self.assertEqual(error.exit_code, EXIT_CONFLICT)
                self.assertEqual(error.details,
                                 {"reason": "metadata-mismatch", "fields": fields})
                self.assertEqual(
                    [parts for parts in runner.trace if parts and parts[0] == "git"],
                    [])


if __name__ == "__main__":
    unittest.main()
