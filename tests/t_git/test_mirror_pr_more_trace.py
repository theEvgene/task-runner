"""Offline call-trace regressions for signed mirror-pr branch observations."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
for extra in (ROOT / "scripts", ROOT / "scripts" / "lan_bridge", HERE):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import lan_bridge  # noqa: E402
from t_git.errors import TGitError  # noqa: E402
from test_mirror_pr_adapter_support import (  # noqa: E402
    AdapterFixture,
    FakeProviderRunner,
    GITLAB_PROJECT,
    GITLAB_REMOTE,
    PR_URL,
)

SCRIPTS = ("dell_request.py", "lan_bridge.py", "dell_first_import.py")
PINS = (
    "--expected-lenovo-driver-sha256",
    "--expected-dell-driver-sha256",
    "--expected-lenovo-common-sha256",
    "--expected-dell-common-sha256",
    "--expected-bridge-sha256",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cleanup(root: Path) -> None:
    for current, directories, files in os.walk(root):
        for name in files:
            try:
                os.chmod(os.path.join(current, name), stat.S_IWRITE)
            except OSError:
                pass
        for name in directories:
            try:
                os.chmod(os.path.join(current, name), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)


def _git(args: list[str], cwd: Path | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "author@example.invalid",
        "GIT_AUTHOR_DATE": "1700000000 +0000",
        "GIT_COMMITTER_NAME": "Fixture Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.invalid",
        "GIT_COMMITTER_DATE": "1700000000 +0000",
    })
    proc = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgSign=false",
         "-c", f"core.hooksPath={os.devnull}", *args],
        cwd=str(cwd) if cwd else None, capture_output=True, env=env, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", errors="replace"))
    return proc.stdout.decode("utf-8").strip()


class SignedRouteRunner:
    """Provider double that executes the real signed first-import route."""

    def __init__(self, fixture: AdapterFixture,
                 provider: FakeProviderRunner) -> None:
        self.fixture = fixture
        self.provider = provider
        self.trace: list[list[str]] = []
        self.receipts = []

    def _exec(self, argv: list[str]) -> tuple[int, str, str]:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False)
        return proc.returncode, proc.stdout, proc.stderr

    def _run_job(self, job_id: str) -> None:
        raw = lan_bridge.read(str(self.fixture.queue / "jobs"), job_id)
        key = self.fixture.key.read_bytes()
        payload = lan_bridge.open_envelope(raw, key, "job", job_id)
        proc = subprocess.run(
            payload["command"], shell=True, cwd=str(self.fixture.root),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=payload["timeout_seconds"], check=False)
        files = {}
        for declared in payload.get("return_files") or []:
            path = Path(declared)
            if path.is_file():
                files[str(path)] = base64.b64encode(path.read_bytes()).decode("ascii")
        limit = int(payload["max_output_bytes"])
        result = lan_bridge.build_result_payload(
            job_id, "ok" if proc.returncode == 0 else "error", proc.returncode,
            stdout=proc.stdout[:limit], stderr=proc.stderr[:limit],
            started_at=_now(), finished_at=_now(),
            output_truncated=len(proc.stdout) > limit, files=files)
        lan_bridge.publish(str(self.fixture.queue / "results"), job_id,
                           lan_bridge.seal(result, key))

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        parts = [str(part) for part in argv]
        self.trace.append(parts)
        script = Path(parts[1]).name if len(parts) > 1 else ""
        if script == "lan_bridge.py" and len(parts) > 2 and parts[2] == "submit":
            code, out, err = self._exec(parts)
            match = re.search(r"^JOBID=([0-9a-f]{32})\s*$", out, re.MULTILINE)
            if code == 0 and match:
                self._run_job(match.group(1))
            return code, out, err
        if script in SCRIPTS:
            result = self._exec(parts)
            if script == "dell_first_import.py" and result[0] == 0:
                receipt = Path(parts[parts.index("--receipt") + 1])
                self.receipts.append(json.loads(receipt.read_bytes()))
            return result
        return self.provider(parts)


class MirrorPrMoreTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="mirror-pr-trace-"))
        self.addCleanup(_cleanup, self.root)
        self.fixture = AdapterFixture(self.root)
        self.remote = self.root / "gitlab-origin.git"
        self.seed = self.root / "seed"
        _git(["init", "-q", "--bare", "-b", "master", str(self.remote)])
        _git(["init", "-q", "-b", "master", str(self.seed)])
        _git(["remote", "add", "origin", str(self.remote)], self.seed)
        (self.seed / "base.txt").write_text("base\n", encoding="utf-8")
        _git(["add", "base.txt"], self.seed)
        _git(["commit", "-qm", "base"], self.seed)
        self.base_sha = _git(["rev-parse", "HEAD"], self.seed)
        _git(["checkout", "-q", "-b", "feature/topic"], self.seed)
        (self.seed / "feature.txt").write_text("feature\n", encoding="utf-8")
        _git(["add", "feature.txt"], self.seed)
        _git(["commit", "-qm", "feature"], self.seed)
        self.feature_sha = _git(["rev-parse", "HEAD"], self.seed)
        _git(["push", "-q", "origin", "master", "feature/topic"], self.seed)
        self.provider = FakeProviderRunner(self.fixture)
        self.runner = SignedRouteRunner(self.fixture, self.provider)

    def adapter(self, **overrides: object):
        return self.fixture.adapter(
            self.runner, pr_url=PR_URL,
            first_import={"provenance": "fixture"}, **overrides)

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_CONFIG_")}
        env.update({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.remote.as_posix()}.insteadOf",
            "GIT_CONFIG_VALUE_0": GITLAB_REMOTE,
        })
        return env

    def signed_calls(self) -> list[tuple[str, list[str]]]:
        calls = []
        for parts in self.runner.trace:
            if len(parts) > 1:
                name = Path(parts[1]).name
                if name in SCRIPTS:
                    calls.append((name, parts))
        return calls

    def assert_no_direct_gitlab(self) -> None:
        for parts in self.runner.trace:
            program = Path(parts[0]).name.lower()
            self.assertFalse(program in ("git", "git.exe"),
                             f"direct git call: {parts}")
            self.assertNotIn("t-gitlab.py", [Path(part).name for part in parts[:2]],
                             f"direct Dell t-gitlab call: {parts}")
            if program in ("gh", "gh.exe"):
                continue
            self.assertIn(Path(parts[1]).name, SCRIPTS,
                          f"unexpected provider call: {parts}")

    def assert_signed_route(
        self, branch: str, *, absence: bool = False
    ) -> list[tuple[str, list[str]]]:
        calls = self.signed_calls()
        expected = ["dell_request.py", "lan_bridge.py", "dell_first_import.py"]
        if absence:
            expected.append("lan_bridge.py")
        self.assertEqual([name for name, _ in calls], expected)
        request = calls[0][1]
        self.assertIn("--tip-only", request)
        self.assertIn("--tip-only", calls[2][1])
        self.assertEqual(request[2], "first")
        self.assertEqual(request[request.index("--remote-url") + 1], GITLAB_REMOTE)
        self.assertEqual(request[request.index("--ref-full") + 1],
                         f"refs/heads/{branch}")
        self.assertEqual(Path(request[request.index("--shared") + 1]).resolve(),
                         self.fixture.shared.resolve())
        submit = calls[1][1]
        self.assertEqual(submit[2], "submit")
        self.assertEqual(Path(submit[submit.index("--queue") + 1]).resolve(),
                         self.fixture.queue.resolve())
        self.assertEqual(Path(submit[submit.index("--key-file") + 1]).resolve(),
                         self.fixture.key.resolve())
        imported = calls[2][1]
        self.assertEqual(imported[imported.index("--branch") + 1], branch)
        self.assertEqual(imported[imported.index("--remote-url") + 1], GITLAB_REMOTE)
        self.assertEqual(imported[imported.index("--expected-project") + 1],
                         GITLAB_PROJECT)
        self.assertEqual(imported[imported.index("--provenance") + 1], "fixture")
        for pin in PINS:
            self.assertIn(pin, imported)
        if absence:
            fetched = calls[3][1]
            self.assertEqual(fetched[2], "fetch")
            self.assertRegex(fetched[fetched.index("--id") + 1], r"^[0-9a-f]{32}$")
        self.assert_no_direct_gitlab()
        return calls

    def test_observe_base_trace_uses_signed_lenovo_import_only(self) -> None:
        with mock.patch.dict(os.environ, self.env(), clear=True):
            observed = self.adapter().observe_base()
        self.assertEqual(observed, {
            "github": {"branch": "master", "sha": self.provider.github_head},
            "gitlab": {"branch": "master", "sha": self.base_sha},
        })
        self.assert_signed_route("master")
        receipt, = self.runner.receipts
        self.assertEqual(receipt["verdict"], "observed")
        self.assertEqual(receipt["nextAction"], "use the verified tip for this observation only")

    def test_tip_is_fresh_and_full_copy_still_has_history(self) -> None:
        with mock.patch.dict(os.environ, self.env(), clear=True):
            adapter = self.adapter()
            self.assertEqual(adapter.observe_base()["gitlab"]["sha"], self.base_sha)
            _git(["push", "-q", "origin", "HEAD:master"], self.seed)
            self.assertEqual(adapter.observe_base()["gitlab"]["sha"], self.feature_sha)
            records = list(self.fixture.shared.glob("dell-first-*.bundle"))
            self.assertEqual(len(records), 2)
            self.assertEqual({p.read_bytes() for p in records}, {
                f"{sha}\trefs/heads/master\n".encode() for sha in (self.base_sha, self.feature_sha)})
            with adapter._signed_branch("master") as imported:
                self.assertEqual(_git(["rev-parse", "HEAD^"], imported.repo), self.base_sha)

    def test_signed_mode_mismatch_refused(self) -> None:
        build = lan_bridge.build_result_payload

        def wrong_mode(*args, **kwargs):
            result = json.loads(kwargs["stdout"])
            del result["tipOnly"]
            kwargs["stdout"] = json.dumps(result)
            return build(*args, **kwargs)

        with mock.patch.dict(os.environ, self.env(), clear=True), \
                mock.patch.object(lan_bridge, "build_result_payload", wrong_mode):
            with self.assertRaises(TGitError) as caught:
                self.adapter().observe_base()
        self.assertEqual(caught.exception.details["reason"], "source-mismatch")

    def test_disconnected_remote_is_not_absence(self) -> None:
        self.remote = self.root / "offline.git"
        with mock.patch.dict(os.environ, self.env(), clear=True):
            with self.assertRaises(TGitError):
                self.adapter().observe_feature_branches("feature/topic")

    def test_observe_feature_trace_uses_signed_lenovo_import_only(self) -> None:
        self.provider.github_ref_name = "feature/topic"
        self.provider.github_head = "2" * 40
        with mock.patch.dict(os.environ, self.env(), clear=True):
            observed = self.adapter().observe_feature_branches("feature/topic")
        self.assertEqual(observed, {
            "github": "2" * 40,
            "gitlab": self.feature_sha,
        })
        self.assert_signed_route("feature/topic")

    def test_observe_absent_feature_proves_absence_through_signed_route(self) -> None:
        self.provider.github_ref_name = "feature/missing"
        self.provider.github_head = "3" * 40
        with mock.patch.dict(os.environ, self.env(), clear=True):
            observed = self.adapter().observe_feature_branches("feature/missing")
        self.assertEqual(observed, {
            "github": "3" * 40,
            "gitlab": None,
        })
        self.assert_signed_route("feature/missing", absence=True)

    def test_observe_absent_base_refuses_without_direct_fallback(self) -> None:
        self.provider.github_ref_name = "release/missing"
        self.provider.github_head = "4" * 40
        with mock.patch.dict(os.environ, self.env(), clear=True):
            with self.assertRaises(TGitError) as caught:
                self.adapter(base_branch="release/missing").observe_base()
        self.assertEqual(caught.exception.code, "mirror-pr-base-unavailable")
        self.assert_signed_route("release/missing", absence=True)


if __name__ == "__main__":
    unittest.main()
