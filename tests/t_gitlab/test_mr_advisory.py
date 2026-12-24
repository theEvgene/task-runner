from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

from scripts.t_gitlab import core_approval, core_ci, core_mr, core_rebase, core_write, mr_advisory
from scripts.t_gitlab.gitlab_client import GitLabClient
from scripts.t_gitlab.models import TGitlabError


class _FakeClient:
    def __init__(self, responses: dict[str, object] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[tuple[str, str]] = []
        self._runner = object()

    def get(self, host: str, path: str) -> object:
        self.calls.append(("GET", path))
        if path in self.responses:
            val = self.responses[path]
            if isinstance(val, Exception):
                raise val
            return val
        return {}

    def put(self, host: str, path: str, body: dict) -> object:
        self.calls.append(("PUT", path))
        return self.responses.get(f"PUT {path}", {})

    def paginate(self, host: str, path: str) -> dict:
        self.calls.append(("PAGINATE", path))
        if path in self.responses:
            val = self.responses[path]
            if isinstance(val, Exception):
                raise val
            return val
        return {
            "items": [],
            "completeness": {"comprehensive": True, "truncated": False, "server_limits_hit": False},
        }


class TestMrAdvisory(unittest.TestCase):
    URL = "https://gitlab.example.com/group/proj/-/merge_requests/42"

    def test_collect_calls_mr_diagnostics_and_fails_soft(self) -> None:
        fake_mod = types.ModuleType("scripts.t_gitlab.mr_diagnostics")
        captured: dict[str, object] = {}

        def _diagnose(mr, *, approvals=None, discussions=None, checks=None, pipeline=None, target=None):
            captured.update(
                {"mr": mr, "approvals": approvals, "discussions": discussions, "checks": checks, "pipeline": pipeline, "target": target}
            )
            return {"issues": [{"code": "draft_mr"}], "unknown": []}

        fake_mod.diagnose = _diagnose  # type: ignore[attr-defined]
        client = _FakeClient(
            {
                "/projects/group%2Fproj/merge_requests/42/discussions": {"items": [{"id": "d1"}]},
                "/projects/group%2Fproj/merge_requests/42/approval_state": {"rules": []},
                "/projects/group%2Fproj/merge_requests/42/pipelines": {"items": [{"id": 9, "sha": "abc"}]},
            }
        )
        with patch.dict(sys.modules, {"scripts.t_gitlab.mr_diagnostics": fake_mod}):
            res = mr_advisory.collect(client, self.URL, {"iid": 42, "sha": "abc"}, approvals={"approved_by": []})
        self.assertEqual(res, {"issues": [{"code": "draft_mr"}], "unknown": []})
        self.assertEqual(captured["target"], self.URL)
        self.assertEqual(captured["approvals"], {"approved_by": []})
        self.assertEqual(captured["discussions"], [{"id": "d1"}])

    def test_collect_fails_soft_when_mr_diagnostics_raises(self) -> None:
        fake_mod = types.ModuleType("scripts.t_gitlab.mr_diagnostics")

        def _boom(*args, **kwargs):
            raise RuntimeError("boom")

        fake_mod.diagnose = _boom  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"scripts.t_gitlab.mr_diagnostics": fake_mod}):
            res = mr_advisory.collect(_FakeClient(), self.URL, {"iid": 42, "sha": "abc"})
        self.assertEqual(res, {"issues": [], "unknown": [{"field": "diagnostics", "reason": "unavailable"}]})

    def test_overview_gets_status_checks_and_pipeline_failure_distinguished(self) -> None:
        class _OverviewClient:
            def get(self, host: str, path: str, **kwargs):
                if path.endswith("/merge_requests/42"):
                    return {"iid": 42, "sha": "abc123", "state": "opened", "web_url": TestMrAdvisory.URL}
                if path.endswith("/status_checks"):
                    return [{"name": "lint", "status": "failed"}, {"name": "build", "status": "pending"}]
                if path.endswith("/approvals"):
                    return {"approvals_left": 0, "approvals_required": 1, "approved_by": [{"user": {"username": "a"}}]}
                return {}

            def paginate(self, host: str, path: str, **kwargs):
                if path.endswith("/pipelines"):
                    raise RuntimeError("pipelines down")
                return {"items": []}

        res = mr_advisory.collect(_OverviewClient(), self.URL)
        codes = {i["code"] for i in res["issues"]}
        self.assertIn("external_check_failed", codes)
        self.assertIn("external_check_pending", codes)
        self.assertNotIn("ci_missing", codes)
        self.assertIn({"field": "pipeline", "reason": "unavailable"}, res["unknown"])

    def test_mutations_attach_diagnostics_when_available(self) -> None:
        diag = {"issues": [], "unknown": ["checks"]}
        with patch.object(mr_advisory, "collect", return_value=diag) as mock_collect:
            # set-draft both ways
            c_draft = _FakeClient(
                {
                    "/projects/group%2Fproj/merge_requests/42": {"iid": 42, "title": "Draft: Test", "draft": True, "sha": "abc"},
                }
            )
            payload_d, code_d = core_mr.set_draft(c_draft, mr_url=self.URL, draft=True)
            self.assertEqual(code_d, 0)
            self.assertEqual(payload_d["diagnostics"], diag)

            c_ready = _FakeClient(
                {
                    "/projects/group%2Fproj/merge_requests/42": {"iid": 42, "title": "Test", "draft": False, "sha": "abc"},
                }
            )
            payload_r, code_r = core_mr.set_draft(c_ready, mr_url=self.URL, draft=False)
            self.assertEqual(code_r, 0)
            self.assertEqual(payload_r["diagnostics"], diag)

            # resolve
            c_res = _FakeClient(
                {
                    "/projects/group%2Fproj/merge_requests/42/discussions/disc1": {
                        "id": "disc1",
                        "notes": [{"resolvable": True, "resolved": True}],
                    }
                }
            )
            payload_res, code_res = core_write.resolve_discussion(c_res, mr_url=self.URL, discussion_id="disc1", resolved=True)
            self.assertEqual(code_res, 0)
            self.assertEqual(payload_res["diagnostics"], diag)

            self.assertEqual(mock_collect.call_count, 3)

    def test_paginate_completeness_first_and_later_page_failures(self) -> None:
        unresolved_disc = {"id": "d1", "notes": [{"resolvable": True, "resolved": False}]}
        failed_pipe = {"id": 99, "sha": "abc123", "status": "failed"}

        for fail_target, fail_page in (
            ("discussions", 1),
            ("discussions", 2),
            ("pipelines", 1),
            ("pipelines", 2),
        ):
            with self.subTest(fail_target=fail_target, fail_page=fail_page):
                client = GitLabClient(runner=object())

                def _get(host: str, path: str, **kwargs):
                    if path.endswith("/merge_requests/42"):
                        return {"iid": 42, "sha": "abc123", "state": "opened", "web_url": self.URL}
                    if path.endswith("/approvals"):
                        return {"approvals_left": 0, "approvals_required": 0, "approved_by": []}
                    if path.endswith("/approval_state"):
                        return {"rules": []}
                    if path.endswith("/status_checks"):
                        return []
                    if path.endswith("/pipelines/99"):
                        return failed_pipe
                    return {}

                def _get_page(host: str, path: str, **kwargs):
                    if "/discussions" in path:
                        if fail_target == "discussions" and f"page={fail_page}" in path:
                            raise TGitlabError("api_error", "discussions page failed")
                        if "page=1" in path:
                            return [unresolved_disc], {"x-next-page": "2"}
                        return [], {"x-next-page": ""}
                    if "/pipelines" in path:
                        if fail_target == "pipelines" and f"page={fail_page}" in path:
                            raise TGitlabError("api_error", "pipelines page failed")
                        if "page=1" in path:
                            return [failed_pipe], {"x-next-page": "2"}
                        return [], {"x-next-page": ""}
                    return [], {"x-next-page": ""}

                with patch.object(client, "get", side_effect=_get), patch.object(client, "get_page", side_effect=_get_page):
                    res = mr_advisory.collect(client, self.URL)
                    codes = {i["code"] for i in res["issues"]}
                    self.assertNotIn("ci_missing", codes)
                    if fail_target == "discussions":
                        self.assertTrue(
                            any(u.get("field") == "discussions" and f"page_{fail_page}_error:api_error" in u.get("reason", "") for u in res["unknown"])
                        )
                        if fail_page == 2:
                            self.assertIn("unresolved_discussions", codes)
                    else:
                        self.assertTrue(
                            any(u.get("field") == "pipeline" and f"page_{fail_page}_error:api_error" in u.get("reason", "") for u in res["unknown"])
                        )
                        if fail_page == 2:
                            self.assertIn("ci_failed", codes)

                    ov_payload, ov_code = core_ci.read_overview(client, mr_url=self.URL)
                    self.assertEqual(ov_code, 6)
                    ov_diag = ov_payload["diagnostics"]
                    ov_codes = {i["code"] for i in ov_diag["issues"]}
                    self.assertNotIn("ci_missing", ov_codes)
                    expected_field = "discussions" if fail_target == "discussions" else "pipeline"
                    self.assertTrue(
                        any(u.get("field") == expected_field and f"page_{fail_page}_error:api_error" in u.get("reason", "") for u in ov_diag["unknown"])
                    )


if __name__ == "__main__":
    unittest.main()
