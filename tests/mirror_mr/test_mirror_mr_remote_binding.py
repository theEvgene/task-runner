"""Offline destination-binding tests for mirror-mr refresh pushes and readback."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import (BASE_BRANCH, FEATURE_BRANCH, MR_IID, Workspace,
                            fixture_worker_cwd, git, run)  # noqa: E402
from mirror_mr_common import Stop  # noqa: E402
from mirror_mr_remote import verify_mirror_remote  # noqa: E402

MIRROR_REPO = "owner/private-mirror"
CANONICAL = f"https://github.com/{MIRROR_REPO}.git"


class MirrorRemoteUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mirror-remote-"))
        self.repo = self.root / "mirror"
        self.repo.mkdir()
        git("init", "-q", cwd=self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def origin(self, url: str, push: tuple[str, ...] = (),
               extra: tuple[tuple[str, str], ...] = ()) -> None:
        git("remote", "add", "origin", url, cwd=self.repo)
        for push_url in push:
            git("config", "--add", "remote.origin.pushurl", push_url,
                cwd=self.repo)
        for key, value in extra:
            git("config", "--add", key, value, cwd=self.repo)

    def assert_rejected(self, *, allow_local_fixture: bool = False) -> None:
        with self.assertRaises(Stop) as caught:
            verify_mirror_remote(self.repo, MIRROR_REPO,
                                 allow_local_fixture=allow_local_fixture)
        self.assertEqual(caught.exception.reason, "destination-unverified")

    def test_matching_https_and_ssh_urls_pass(self) -> None:
        self.origin(CANONICAL)
        verify_mirror_remote(self.repo, MIRROR_REPO)
        git("remote", "set-url", "origin",
            f"git@github.com:{MIRROR_REPO}.git", cwd=self.repo)
        verify_mirror_remote(self.repo, MIRROR_REPO)
        git("remote", "set-url", "origin",
            f"https://github.com/{MIRROR_REPO}", cwd=self.repo)
        verify_mirror_remote(self.repo, MIRROR_REPO)

    def test_ssh_git_user_with_default_or_explicit_port(self) -> None:
        self.origin(CANONICAL)
        for port in ("", ":22"):
            for suffix in ("", ".git"):
                with self.subTest(port=port, suffix=suffix):
                    url = f"ssh://git@github.com{port}/{MIRROR_REPO}{suffix}"
                    git("remote", "set-url", "origin", url, cwd=self.repo)
                    verify_mirror_remote(self.repo, MIRROR_REPO)

    def test_unsafe_ssh_and_https_push_urls_are_rejected(self) -> None:
        self.origin(CANONICAL)
        for base in ("ssh://other@github.com", "ssh://git:password@github.com",
                     "ssh://git@github.com:2222", "ssh://git@other.example",
                     "https://git@github.com", "https://github.com:22"):
            with self.subTest(base=base):
                git("config", "remote.origin.pushurl", f"{base}/{MIRROR_REPO}.git",
                    cwd=self.repo)
                self.assert_rejected()

    def test_differing_pushurl_rewrite_is_rejected(self) -> None:
        self.origin(CANONICAL, push=("https://github.com/owner/other.git",))
        self.assert_rejected()

    def test_insteadof_and_pushinsteadof_rewrites_use_effective_urls(self) -> None:
        self.origin(CANONICAL, extra=((
            f"url.https://evil.example/{MIRROR_REPO}.pushInsteadOf",
            CANONICAL),))
        self.assert_rejected()

    def test_insteadof_fetch_rewrite_is_rejected(self) -> None:
        self.origin(CANONICAL, extra=((
            f"url.https://evil.example/{MIRROR_REPO}.insteadOf",
            CANONICAL),))
        self.assert_rejected()

    def test_multiple_fetch_urls_are_rejected(self) -> None:
        self.origin(CANONICAL)
        git("config", "--add", "remote.origin.url", CANONICAL, cwd=self.repo)
        self.assert_rejected()

    def test_multiple_pushurls_are_rejected(self) -> None:
        self.origin(CANONICAL, push=(CANONICAL, CANONICAL))
        self.assert_rejected()

    def test_local_fixture_requires_explicit_seam_and_matching_suffix(self) -> None:
        good = self.root / "github" / "owner" / "private-mirror.git"
        bad = self.root / "github" / "owner" / "other.git"
        for path in (good, bad):
            path.parent.mkdir(parents=True, exist_ok=True)
            git("init", "-q", "--bare", str(path))
        git("remote", "add", "origin", str(good), cwd=self.repo)
        self.assert_rejected()
        verify_mirror_remote(self.repo, MIRROR_REPO,
                             allow_local_fixture=True)
        git("remote", "set-url", "origin", str(bad), cwd=self.repo)
        self.assert_rejected(allow_local_fixture=True)


def refresh_round(ws: Workspace):
    state_path = ws.root / "refresh-state.json"
    receipt_path = ws.root / "refresh-receipt.json"
    cmd = [sys.executable, str(SCRIPTS / "mirror_mr.py"), "refresh",
           "--mr", str(MR_IID),
           "--mapping-file", str(ws.mapping), "--shared", str(ws.shared),
           "--mirror-dir", str(ws.mirror), "--queue", str(ws.queue),
           "--key-file", str(ws.key),
           "--lenovo-checkout", fixture_worker_cwd(ws.lenovo),
           "--python", ws.python, "--lenovo-driver-dir", str(SCRIPTS),
           "--state", str(state_path), "--receipt", str(receipt_path),
           "--discussion-map", str(ws.root / "discussions-map.json"),
           "--fetch-timeout", "0.4", "--poll", "0.05",
           "--github-dir", str(TESTS_DIR), "--discussions", "open"]
    proc = run(cmd, env=ws.env())
    if proc.returncode == 3 and state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("jobId"):
            ws.run_job(state["jobId"])
            proc = run(cmd, env=ws.env())
    receipt = json.loads(receipt_path.read_text(encoding="utf-8")) \
        if receipt_path.is_file() else None
    import_states = sorted(ws.root.glob("refresh-state.import-*.json"))
    state = json.loads(import_states[-1].read_text(encoding="utf-8")) \
        if import_states else None
    return proc, receipt, state


class RefreshRemoteBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace().build()

    def tearDown(self) -> None:
        self.ws.teardown()

    def other_remote(self, name: str = "other") -> Path:
        path = self.ws.root / "github" / "owner" / f"{name}.git"
        path.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", BASE_BRANCH, str(path))
        return path

    def test_valid_target_pushes_both_exact_refs(self) -> None:
        proc, receipt, state = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["reason"], "refreshed")
        self.assertTrue(state["refsPushed"])
        heads = git("ls-remote", "--heads", str(self.ws.github_origin))
        self.assertIn(self.ws.base, heads)
        self.assertIn(self.ws.feature, heads)

    def test_differing_pushurl_refuses_with_zero_pushes(self) -> None:
        other = self.other_remote()
        git("config", "remote.origin.pushurl", str(other), cwd=self.ws.mirror)
        proc, receipt, state = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(receipt["reason"], "destination-unverified")
        self.assertFalse(state["refsPushed"])
        self.assertEqual(
            git("ls-remote", "--heads", str(self.ws.github_origin)), "")
        self.assertEqual(git("ls-remote", "--heads", str(other)), "")
        self.assertEqual(
            json.loads(self.ws.github_state.read_text(encoding="utf-8"))["prs"],
            {})

    def test_multiple_pushurls_refuse_with_zero_pushes(self) -> None:
        other = self.other_remote()
        git("config", "remote.origin.pushurl", str(self.ws.github_origin),
            cwd=self.ws.mirror)
        git("config", "--add", "remote.origin.pushurl", str(other),
            cwd=self.ws.mirror)
        proc, receipt, state = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(receipt["reason"], "destination-unverified")
        self.assertFalse(state["refsPushed"])
        self.assertEqual(
            git("ls-remote", "--heads", str(self.ws.github_origin)), "")
        self.assertEqual(git("ls-remote", "--heads", str(other)), "")

    def test_multiple_fetch_urls_refuse_with_zero_pushes(self) -> None:
        other = self.other_remote()
        git("config", "--add", "remote.origin.url", str(other),
            cwd=self.ws.mirror)
        proc, receipt, state = refresh_round(self.ws)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(receipt["reason"], "destination-unverified")
        self.assertFalse(state["refsPushed"])
        self.assertEqual(
            git("ls-remote", "--heads", str(self.ws.github_origin)), "")
        self.assertEqual(git("ls-remote", "--heads", str(other)), "")


if __name__ == "__main__":
    unittest.main()
