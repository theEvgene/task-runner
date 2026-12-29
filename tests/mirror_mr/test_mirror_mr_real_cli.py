"""Fast unit tests for real-CLI compatibility (no network, no git).

Covers the blocking gap: real GitLab API MR responses carry
``diff_refs:{base_sha,head_sha,start_sha}``, ``sha``, ``state``,
``source_branch``/``target_branch`` and no flat ``targetSha``. The open
route fetches the live target tip through the canonical t-gitlab
transport (a ``GitLabClient.get``-shaped callable, never a ``glab``
subprocess or ``mr view``), the merged route reads the diff base,
identity must bind to the exact requested MR URL/IID, and the
entrypoint tests below run the real driver ``main()`` against the
fixture transport and assert the required metadata end to end.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import call, patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(SCRIPTS))

import lenovo_mr_export as open_driver  # noqa: E402
import lenovo_mr_history_export as hist_driver  # noqa: E402
from mirror_mr_common import Stop, check_export_identity  # noqa: E402

HOST = "gitlab.example.invalid"
PROJECT = "group/project"
IID = 7
MR_URL = f"https://{HOST}/{PROJECT}/-/merge_requests/{IID}"
HEAD = "a" * 40
DIFF_BASE = "b" * 40
START = "c" * 40
LIVE_TIP = "d" * 40

REQUEST = {"gitlabHost": HOST, "gitlabProject": PROJECT, "mrIid": IID,
           "mrUrl": MR_URL}


def open_api_record() -> dict:
    return {"id": 1, "iid": IID, "state": "opened",
            "source_branch": "feature/open-142", "target_branch": "main",
            "sha": HEAD,
            "diff_refs": {"base_sha": DIFF_BASE, "head_sha": HEAD,
                          "start_sha": START},
            "web_url": MR_URL, "title": "t", "description": "d"}


def merged_api_record() -> dict:
    return {"id": 1, "iid": IID, "state": "merged",
            "source_branch": "feature/open-142", "target_branch": "main",
            "sha": HEAD,
            "diff_refs": {"base_sha": DIFF_BASE, "head_sha": HEAD,
                          "start_sha": START},
            "web_url": MR_URL, "title": "t", "description": "d"}


class RealCliTests(unittest.TestCase):
    def test_open_real_response_uses_live_tip_not_diff_base(self) -> None:
        """The live target tip wins; a stale diff base never becomes target."""

        observed = open_driver.normalise(open_api_record(), REQUEST, LIVE_TIP)
        self.assertEqual(observed["sourceSha"], HEAD)
        self.assertEqual(observed["targetSha"], LIVE_TIP)
        self.assertNotEqual(observed["targetSha"], DIFF_BASE)

    def test_open_head_divergence_refuses_as_moved(self) -> None:
        """sha vs diff head divergence is a move, never a silent snapshot."""

        record = open_api_record()
        record["diff_refs"] = {"base_sha": DIFF_BASE, "head_sha": "e" * 40,
                               "start_sha": START}
        with self.assertRaises(Stop) as ctx:
            open_driver.normalise(record, REQUEST, LIVE_TIP)
        self.assertEqual(ctx.exception.reason, "mr-moved")

    def test_open_missing_live_tip_refuses(self) -> None:
        """Without the live tip the diff base alone proves nothing."""

        with self.assertRaises(Stop) as ctx:
            open_driver.normalise(open_api_record(), REQUEST, None)
        self.assertEqual(ctx.exception.reason, "mr-unreadable")

    def test_open_identity_binds_exact_mr(self) -> None:
        """Another IID or URL never satisfies this request."""

        bad_iid = open_api_record()
        bad_iid["iid"] = IID + 1
        with self.assertRaises(Stop):
            open_driver.normalise(bad_iid, REQUEST, LIVE_TIP)
        bad_url = open_api_record()
        bad_url["web_url"] = bad_url["web_url"].replace(f"/{IID}", "/99")
        with self.assertRaises(Stop):
            open_driver.normalise(bad_url, REQUEST, LIVE_TIP)

    def test_open_route_uses_canonical_transport_and_branch_tip(self) -> None:
        """The open read is two t-gitlab GETs: MR plus live branch tip."""

        seen: list[tuple[str, str]] = []

        def fake_get(host: str, path: str):
            seen.append((host, path))
            if "/merge_requests/" in path:
                return open_api_record()
            if "/repository/branches/" in path:
                return {"commit": {"id": LIVE_TIP}}
            raise AssertionError(f"unexpected endpoint: {path}")

        observed = open_driver.read_mr(REQUEST, fake_get)
        self.assertEqual(observed["sourceSha"], HEAD)
        self.assertEqual(observed["targetSha"], LIVE_TIP)
        self.assertFalse(hasattr(open_driver, "via_glab"))
        self.assertFalse(hasattr(open_driver, "glab_api"))
        self.assertEqual(seen[0][0], HOST)
        self.assertTrue(seen[0][1].endswith("/merge_requests/7"), seen)
        self.assertIn("/repository/branches/", seen[1][1])
        self.assertEqual(len(seen), 2)

    def test_merged_real_response_reads_diff_base(self) -> None:
        """Merged history uses diff base/head, not a flat target SHA."""

        observed = hist_driver.normalise(merged_api_record(), REQUEST)
        self.assertEqual(observed["headSha"], HEAD)
        self.assertEqual(observed["baseSha"], DIFF_BASE)

    def test_merged_route_uses_canonical_transport(self) -> None:
        """Merged reads go through the t-gitlab transport, never a subprocess."""

        seen: list[tuple[str, str]] = []

        def fake_get(host: str, path: str):
            seen.append((host, path))
            return merged_api_record()

        observed = hist_driver.read_mr(REQUEST, fake_get)
        self.assertEqual(observed["headSha"], HEAD)
        self.assertEqual(seen[0][0], HOST)
        self.assertTrue(seen[0][1].endswith("/merge_requests/7"), seen)
        self.assertFalse(hasattr(hist_driver, "via_glab"))
        self.assertFalse(hasattr(hist_driver, "glab_api"))

    def test_deleted_source_requires_matching_mr_head_and_present_commit(self) -> None:
        checkout = Path("checkout")
        token = "c1d2e3f4a5b60718"
        tmp = f"refs/tmp/mirror-mr/{token}/mr-head"
        for resolved, present, expected in (
            (HEAD, True, True),
            (HEAD, False, False),
            (LIVE_TIP, True, False),
        ):
            with self.subTest(resolved=resolved, present=present):
                replies = [(True, ""), (True, resolved)]
                commands = [
                    call(checkout, "fetch", "-q", "origin",
                         f"refs/merge-requests/{IID}/head:{tmp}"),
                    call(checkout, "rev-parse", "--verify", f"{tmp}^{{commit}}"),
                ]
                if resolved == HEAD:
                    replies.append((present, ""))
                    commands.append(call(checkout, "cat-file", "-e", f"{HEAD}^{{commit}}"))
                replies.append((True, ""))
                commands.append(call(checkout, "update-ref", "-d", tmp))
                with patch.object(hist_driver, "ensure_object", return_value=False) as miss, \
                        patch.object(hist_driver, "git_ok", side_effect=replies) as git:
                    result = hist_driver.ensure_head(checkout, HEAD, IID, token)
                miss.assert_called_once_with(checkout, HEAD, token, "head")
                self.assertIs(result, expected)
                self.assertEqual(git.call_args_list, commands)

    def test_flow_dir_flag_is_retired_on_both_drivers(self) -> None:
        args = ["--request", "mirror-request-c1d2e3f4a5b60718.json",
                "--request-sha256", "a" * 64, "--flow-dir", "obsolete"]
        for driver in (open_driver, hist_driver):
            with (
                self.subTest(driver=driver.__name__),
                redirect_stdout(StringIO()) as out,
                patch.object(driver, "load_transport") as load,
                patch.object(driver, "validated") as validate,
                patch.object(driver, "export") as export,
            ):
                self.assertEqual(driver.main(args), 2)
                refused = json.loads(out.getvalue())
                self.assertEqual(refused["outcome"], "refused")
                self.assertEqual(refused["reason"], "usage")
                self.assertIn("--flow-dir is retired", refused["detail"])
                load.assert_not_called()
                validate.assert_not_called()
                export.assert_not_called()

    def test_payload_identity_binds_mr_url_and_iid(self) -> None:
        """A sealed payload for another MR proves nothing for this one."""

        good = {"mrUrl": MR_URL, "mrIid": IID}
        check_export_identity(good, MR_URL, IID)
        with self.assertRaises(Stop):
            check_export_identity({"mrUrl": MR_URL, "mrIid": IID + 1},
                                  MR_URL, IID)
        with self.assertRaises(Stop):
            check_export_identity(
                {"mrUrl": MR_URL.replace(f"/{IID}", "/99"), "mrIid": 99},
                MR_URL, IID)


class DriverEntrypointTests(unittest.TestCase):
    """Real driver main() through the fixture transport: required metadata.

    The entrypoint runs the full observe-resolve-export-reobserve path
    with no network: the t-gitlab transport is answered from the
    ``MIRROR_FIXTURE_GITLAB`` stub file and git objects come from the
    disposable origin. Every required metadata field is asserted.
    """

    def setUp(self) -> None:
        sys.path.insert(0, str(TESTS_DIR))
        from mirror_fixture import Workspace
        self.ws = Workspace().build()
        self.addCleanup(self.ws.teardown)
        old = os.environ.get("MIRROR_FIXTURE_GITLAB")
        os.environ["MIRROR_FIXTURE_GITLAB"] = str(self.ws.gitlab_state)
        self.addCleanup(lambda: (
            os.environ.pop("MIRROR_FIXTURE_GITLAB", None),
            old is not None and os.environ.__setitem__(
                "MIRROR_FIXTURE_GITLAB", old)))

    def _request_path(self, token: str) -> tuple[Path, str]:
        from mirror_fixture import (GITLAB_HOST, MR_IID, MR_URL, PROJECT)
        request = {
            "schema": "mirror-mr-request/1", "token": token,
            "mrUrl": MR_URL, "gitlabHost": GITLAB_HOST,
            "gitlabProject": PROJECT, "mrIid": MR_IID,
            "mirrorRepo": "owner/private-mirror",
            "shared": str(self.ws.shared),
            "lenovoCheckout": str(self.ws.lenovo),
            "bundleName": f"mirror-mr-{token}.bundle",
            "manifestName": f"mirror-mr-{token}.manifest.json",
        }
        path = self.ws.root / f"mirror-request-{token}.json"
        raw = (json.dumps(request, ensure_ascii=False,
                          separators=(",", ":")) + "\n").encode("utf-8")
        path.write_bytes(raw)
        import hashlib
        return path, hashlib.sha256(raw).hexdigest()

    def _run_main(self, driver, token: str) -> tuple[int, dict]:
        path, digest = self._request_path(token)
        out = StringIO()
        with redirect_stdout(out):
            code = driver.main(["--request", str(path),
                                "--request-sha256", digest])
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertTrue(lines, "driver printed no JSON result")
        return code, json.loads(lines[-1])

    def test_open_entrypoint_exports_required_metadata(self) -> None:
        from mirror_fixture import FEATURE_BRANCH, BASE_BRANCH
        code, result = self._run_main(open_driver, "a1b2c3d4e5f60718")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "opened")
        self.assertEqual(result["title"], "Add the feature")
        self.assertEqual(result["description"], "Review this change.")
        self.assertEqual(result["sourceBranch"], FEATURE_BRANCH)
        self.assertEqual(result["targetBranch"], BASE_BRANCH)
        self.assertEqual(result["sourceSha"], self.ws.feature)
        self.assertEqual(result["targetSha"], self.ws.base)
        for name in ("bundleName", "manifestName", "sha256", "manifestDigest",
                     "mergeBase", "ancestry"):
            self.assertTrue(result.get(name), name)
        self.assertTrue((self.ws.shared / result["bundleName"]).is_file())
        self.assertTrue((self.ws.shared / result["manifestName"]).is_file())

    def test_merged_entrypoint_exports_historical_metadata(self) -> None:
        from mirror_fixture import BASE_BRANCH, FEATURE_BRANCH
        state = json.loads(self.ws.gitlab_state.read_text(encoding="utf-8"))
        state["mrs"]["7"]["status"] = "merged"
        self.ws.gitlab_state.write_text(json.dumps(state), encoding="utf-8")
        code, result = self._run_main(hist_driver, "b1c2d3e4f5a60718")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "merged")
        self.assertEqual(result["title"], "Add the feature")
        self.assertEqual(result["description"], "Review this change.")
        self.assertEqual(result["sourceBranch"], FEATURE_BRANCH)
        self.assertEqual(result["targetBranch"], BASE_BRANCH)
        self.assertEqual(result["headSha"], self.ws.feature)
        self.assertEqual(result["baseSha"], self.ws.base)
        self.assertTrue(result["authoritativeDigest"])
        self.assertIn("work.txt", result["authoritativeFiles"])
        self.assertTrue((self.ws.shared / result["bundleName"]).is_file())
        self.assertTrue((self.ws.shared / result["manifestName"]).is_file())


if __name__ == "__main__":
    raise SystemExit(unittest.main())
