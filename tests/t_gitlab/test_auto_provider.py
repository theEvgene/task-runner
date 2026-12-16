"""Provider."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from t_gitlab.auto_provider import Provider, user_id  # noqa: E402
from t_gitlab.core_write import resolve_discussion  # noqa: E402
from t_gitlab.models import EXIT_INCOMPLETE, EXIT_UNKNOWN_MUTATION, TGitlabError  # noqa: E402
from t_gitlab.remediation_guard import discussion_digest  # noqa: E402

HOST = "gitlab.tcsbank.ru"
PROJECT = "team/app"
ENC = "team%2Fapp"
IID = 11
URL = f"https://{HOST}/{PROJECT}/-/merge_requests/{IID}"
SHA1, SHA2 = "a" * 40, "b" * 40
TARGET_TIP, MERGE_SHA, SQUASH_SHA = "e" * 40, "c" * 40, "d" * 40
COMPLETE = {"comprehensive": True, "truncated": False, "server_limits_hit": False, "reasons": []}


def thread(thread_id: str, *, resolved: bool, resolvable: bool = True, body: str = "address review") -> dict:
    return {
        "id": thread_id,
        "individual_note": False,
        "notes": [{
            "id": 100 + int(thread_id.lstrip("d") or "1"),
            "body": body,
            "author": {"username": "reviewer"},
            "system": False,
            "position": None,
            "resolvable": resolvable,
            "resolved": resolved if resolvable else None,
        }],
    }


class FakeProviderGitLab:
    def __init__(self) -> None:
        self._runner = None
        self.user = {"id": 42, "username": "bot"}
        self.mr = {
            "iid": IID, "web_url": URL, "title": "feat: auto", "state": "opened",
            "draft": False, "sha": SHA1, "source_branch": "feat/1", "target_branch": "main",
            "author": {"id": 42, "username": "bot"}, "detailed_merge_status": "mergeable",
            "has_conflicts": False, "merge_error": None, "rebase_in_progress": False, "squash": True,
        }
        self.list_items: list[dict] = []
        self.list_completeness = dict(COMPLETE)
        self.discussions: dict[str, dict] = {}
        self.discussions_completeness = dict(COMPLETE)
        self.pipelines = [{"id": 7, "sha": SHA1, "status": "success"}]
        self.pipeline_completeness = dict(COMPLETE)
        self.details = {7: {"id": 7, "sha": SHA1, "status": "success"}}
        self.approvals = {"approved_by": [{"user": {"username": "reviewer"}}]}
        self.approval_state = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}
        self.devplatform_error: TGitlabError | None = None
        self.branches = {"main": {"commit": {"id": TARGET_TIP}}, "feat/1": {"commit": {"id": SHA1}}}
        self.ancestors = {(TARGET_TIP, SHA1)}
        self.next_rebase_sha = SHA2
        self.change_sha_on_get = 0
        self.changed_sha = SHA2
        self.mr_gets = 0
        self.on_put_resolve = None
        self.put_calls: list[tuple[str, dict]] = []
        self.merge_calls: list[dict] = []
        self.rebase_calls: list[dict] = []
        self.resolve_calls: list[tuple[str, dict]] = []

    def add_mr(self, iid: int, *, author_id: int = 42, target: str = "main", state: str = "opened", draft: bool = False) -> None:
        self.list_items.append({
            "iid": iid, "web_url": f"https://{HOST}/{PROJECT}/-/merge_requests/{iid}",
            "state": state, "draft": draft, "target_branch": target,
            "author": {"id": author_id, "username": "bot" if author_id == 42 else "other"},
        })

    def read_devplatform(self, *args):
        if self.devplatform_error is not None:
            raise self.devplatform_error
        return copy.deepcopy(self.approvals)

    def _mr_key(self, bare: str):
        prefix = f"/projects/{ENC}/merge_requests/{IID}"
        if bare == prefix:
            return ""
        if bare.startswith(prefix + "/"):
            return bare[len(prefix):]
        return None

    def _detail(self, pid: int):
        if pid not in self.details: raise TGitlabError("gitlab_not_found", f"pipeline {pid} unavailable", exit_code=1)
        return copy.deepcopy(self.details[pid])

    def get(self, host: str, path: str):
        if path.startswith(f"/projects/{ENC}/repository/merge_base"):
            anc, desc = (parse_qs(urlsplit(path).query).get("refs[]", []) + ["", ""])[:2]
            return {"id": anc if (anc, desc) in self.ancestors else "0" * 40}
        bare = path.split("?", 1)[0]
        if bare == "/user": return copy.deepcopy(self.user)
        pp = f"/projects/{ENC}/pipelines/"
        if bare.startswith(pp): return self._detail(int(bare[len(pp):]))
        suffix = self._mr_key(bare)
        if suffix == "":
            self.mr_gets += 1
            doc = copy.deepcopy(self.mr)
            if self.change_sha_on_get and self.mr_gets == self.change_sha_on_get: doc["sha"] = self.changed_sha
            return doc
        if suffix == "/approval_state": return copy.deepcopy(self.approval_state)
        if suffix and suffix.startswith("/discussions/"):
            disc_id = suffix.split("/")[-1]
            if disc_id not in self.discussions: raise TGitlabError("gitlab_not_found", "discussion unavailable", exit_code=1)
            return copy.deepcopy(self.discussions[disc_id])
        if suffix and suffix.startswith("/pipelines/"): return self._detail(int(suffix.split("/")[-1]))
        branch = f"/projects/{ENC}/repository/branches/"
        if bare.startswith(branch):
            name = unquote(bare[len(branch):])
            if name not in self.branches: raise TGitlabError("gitlab_not_found", "branch unavailable", exit_code=1)
            return copy.deepcopy(self.branches[name])
        raise TGitlabError("gitlab_not_found", f"unhandled GET {path}", exit_code=1)

    def paginate(self, host: str, path: str):
        bare = path.split("?", 1)[0]
        if bare == f"/projects/{ENC}/merge_requests":
            return {"items": copy.deepcopy(self.list_items), "completeness": dict(self.list_completeness)}
        suffix = self._mr_key(bare)
        if suffix == "/discussions":
            return {"items": copy.deepcopy(list(self.discussions.values())), "completeness": dict(self.discussions_completeness)}
        if suffix == "/pipelines":
            return {"items": copy.deepcopy(self.pipelines), "completeness": dict(self.pipeline_completeness)}
        raise TGitlabError("gitlab_not_found", f"unhandled paginate {path}", exit_code=1)

    def put(self, host: str, path: str, body: dict | None = None):
        payload = dict(body or {})
        bare = path.split("?", 1)[0]
        self.put_calls.append((bare, payload))
        suffix = self._mr_key(bare)
        if suffix == "/merge":
            self.merge_calls.append(payload)
            if payload.get("sha") != self.mr.get("sha"): raise TGitlabError("gitlab_conflict", "head changed", exit_code=4)
            self.mr.update(state="merged", merged_at="2026-12-16T10:00:00Z", merge_commit_sha=MERGE_SHA,
                           squash_commit_sha=SQUASH_SHA if payload.get("squash") else None)
            return copy.deepcopy(self.mr)
        if suffix == "/rebase":
            self.rebase_calls.append(payload)
            new_sha = self.next_rebase_sha
            self.mr["sha"] = new_sha
            self.branches["feat/1"] = {"commit": {"id": new_sha}}
            self.ancestors.add((TARGET_TIP, new_sha))
            return copy.deepcopy(self.mr)
        if suffix and suffix.startswith("/discussions/"):
            disc_id = suffix.split("/")[-1]
            self.resolve_calls.append((disc_id, payload))
            disc = self.discussions[disc_id]
            for note in disc["notes"]:
                if note.get("resolvable") is True: note["resolved"] = bool(payload.get("resolved"))
            if self.on_put_resolve: self.on_put_resolve(disc_id, disc)
            return copy.deepcopy(disc)
        raise TGitlabError("gitlab_not_found", f"unhandled PUT {path}", exit_code=1)


class ProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeProviderGitLab(); self.provider = Provider(self.fake)
        p = patch("t_gitlab.devplatform.read_devplatform", side_effect=self.fake.read_devplatform)
        p.start(); self.addCleanup(p.stop)

    def config(self, **o) -> dict:
        c = {"host": HOST, "project": PROJECT, "target_branch": "main", "observe_only": False,
             "resolve_discussions": True, "enabled": True, "user_id": 42}
        c.update(o); return c

    def test_user_id_and_discovery_pagination_own_open_draft(self) -> None:
        self.assertEqual(self.provider.user_id(HOST), 42)
        self.assertEqual(user_id(HOST, self.fake), 42)
        self.fake.add_mr(11, draft=True); self.fake.add_mr(12); self.fake.add_mr(13, state="merged")
        self.fake.add_mr(14, author_id=99); self.fake.add_mr(15, target="release")
        self.assertEqual(self.provider.discover(self.config()), [
            f"https://{HOST}/{PROJECT}/-/merge_requests/11", f"https://{HOST}/{PROJECT}/-/merge_requests/12"])
        self.fake.list_completeness = {**COMPLETE, "comprehensive": False, "truncated": True}
        with self.assertRaises(TGitlabError) as partial: self.provider.discover(self.config())
        self.assertEqual((partial.exception.code, partial.exception.exit_code), ("discovery_incomplete", EXIT_INCOMPLETE))

    def test_discovery_and_inspection_verify_pinned_user_id(self) -> None:
        self.fake.user = {"id": 99, "username": "someone"}
        with self.assertRaises(TGitlabError) as mismatch: self.provider.discover(self.config())
        self.assertEqual(mismatch.exception.code, "auto_user_mismatch")
        with self.assertRaises(TGitlabError) as inspect_mismatch: self.provider.inspect(URL, self.config())
        self.assertEqual(inspect_mismatch.exception.code, "auto_user_mismatch")

    def test_inspect_readiness_approvals_threads_and_ci(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True), "d2": thread("d2", resolved=False),
                                 "d3": thread("d3", resolved=False, resolvable=False)}
        result = self.provider.inspect(URL, self.config())
        self.assertEqual(set(result), {"sha", "target_branch", "eligible", "approved", "threads", "need_rebase",
                                       "ci_passed", "mergeable", "merged"})
        self.assertEqual(result["sha"], SHA1); self.assertEqual(result["target_branch"], "main")
        for key in ("eligible", "approved", "ci_passed", "mergeable"): self.assertTrue(result[key])
        self.assertEqual(result["threads"], {"d2": discussion_digest(self.fake.discussions["d2"])})
        self.assertFalse(result["need_rebase"]); self.assertFalse(result["merged"])

    def inspect_f(self): return self.provider.inspect(URL, self.config())

    def test_inspect_blocks_draft_target_conflict_and_non_owner(self) -> None:
        self.fake.mr["draft"] = True; self.assertFalse(self.inspect_f()["eligible"])
        self.fake.mr["draft"] = False; self.fake.mr["target_branch"] = "release"
        self.assertFalse(self.inspect_f()["eligible"])
        self.fake.mr["target_branch"] = "main"; self.fake.mr["has_conflicts"] = True
        self.fake.mr["detailed_merge_status"] = "conflict"; self.assertFalse(self.inspect_f()["eligible"])
        self.fake.mr["has_conflicts"] = False; self.fake.mr["detailed_merge_status"] = "mergeable"
        self.fake.mr["author"] = {"id": 99, "username": "other"}
        result = self.inspect_f()
        self.assertFalse(result["eligible"]); self.assertFalse(result["approved"])

    def test_inspect_draft_skips_unnecessary_approval_read(self) -> None:
        self.fake.mr["draft"] = True
        self.fake.devplatform_error = TGitlabError("devplatform_unavailable", "down")
        result = self.inspect_f()
        self.assertFalse(result["eligible"]); self.assertFalse(result["approved"])

    def test_inspect_unknown_native_status_fails_closed(self) -> None:
        self.fake.mr["detailed_merge_status"] = "mystery_status"
        result = self.inspect_f()
        for key in ("eligible", "mergeable", "need_rebase"): self.assertFalse(result[key])
        self.assertEqual(self.fake.resolve_calls, [])

    def test_inspect_requires_external_reviewer_rules_and_platform_sha(self) -> None:
        self.fake.approvals = {"approved_by": [{"user": {"username": "bot"}}]}
        self.assertFalse(self.inspect_f()["approved"])
        self.fake.approvals = {"approved_by": [{"user": {"username": "reviewer"}}], "approvals_left": 1}
        self.assertFalse(self.inspect_f()["approved"])
        self.fake.approvals = {"approved_by": [{"user": {"username": "reviewer"}}]}
        self.fake.approval_state = {"rules": [{"name": "review", "approvals_required": 1, "approved": False}]}
        self.assertFalse(self.inspect_f()["approved"])
        self.fake.approval_state = {"rules": [{"name": "review", "approvals_required": -1, "approved": True}]}
        self.assertFalse(self.inspect_f()["approved"])
        self.fake.approval_state = {"rules": [{"name": "review", "approvals_required": 1, "approved": True}]}
        self.fake.devplatform_error = TGitlabError("devplatform_head_mismatch", "head differs")
        self.assertFalse(self.inspect_f()["approved"])

    def test_inspect_requires_current_sha_green_ci_and_native_rebase_need(self) -> None:
        self.fake.details[7]["status"] = "running"; self.assertFalse(self.inspect_f()["ci_passed"])
        self.fake.details[7]["status"] = "success"; self.fake.details[7]["sha"] = SHA2
        self.assertFalse(self.inspect_f()["ci_passed"])
        self.fake.details[7]["sha"] = SHA1
        self.fake.pipeline_completeness = {**COMPLETE, "comprehensive": False}
        self.assertFalse(self.inspect_f()["ci_passed"])
        self.fake.pipeline_completeness = dict(COMPLETE)
        self.fake.ancestors.discard((TARGET_TIP, SHA1)); self.assertFalse(self.inspect_f()["need_rebase"])
        self.fake.mr["detailed_merge_status"] = "need_rebase"; self.assertTrue(self.inspect_f()["need_rebase"])

    def test_inspect_incomplete_threads_and_head_drift_fail_closed(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        self.fake.discussions_completeness = {**COMPLETE, "comprehensive": False}
        with self.assertRaises(TGitlabError) as incomplete: self.inspect_f()
        self.assertEqual((incomplete.exception.code, incomplete.exception.exit_code), ("threads_incomplete", EXIT_INCOMPLETE))
        self.fake.discussions_completeness = dict(COMPLETE)
        self.fake.mr_gets = 0; self.fake.change_sha_on_get = 2; self.fake.changed_sha = SHA2
        drift = self.inspect_f()
        self.assertEqual(drift["sha"], SHA2)
        for key in ("eligible", "approved", "ci_passed", "mergeable"): self.assertFalse(drift[key])
        self.assertEqual(drift["threads"], {})

    def expect_error(self, code, fn, *a, **kw):
        with self.assertRaises(TGitlabError) as caught: fn(*a, **kw)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def test_perform_rebase_fresh_preflight_readback_and_refusals(self) -> None:
        self.fake.mr["detailed_merge_status"] = "need_rebase"
        self.fake.ancestors.discard((TARGET_TIP, SHA1))
        snapshot = self.provider.inspect(URL, self.config())
        self.assertTrue(snapshot["need_rebase"])
        self.assertTrue(self.provider.perform("rebase", URL, self.config(), snapshot))
        self.assertEqual(self.fake.rebase_calls, [{}]); self.assertEqual(self.fake.mr["sha"], SHA2)
        self.fake.mr["sha"] = SHA2; self.fake.branches["feat/1"] = {"commit": {"id": SHA2}}
        self.fake.put_calls.clear(); self.fake.rebase_calls.clear()
        self.expect_error("auto_head_drift", self.provider.perform, "rebase", URL, self.config(), snapshot)
        self.assertEqual(self.fake.rebase_calls, [])
        self.expect_error("auto_observe_only", self.provider.perform, "rebase", URL, self.config(observe_only=True), snapshot)
        self.expect_error("auto_scope_violation", self.provider.perform, "rebase", URL.replace(HOST, "other.example"), self.config(), snapshot)
        self.assertEqual(self.fake.rebase_calls, [])

    def test_perform_rebase_requires_native_need_rebase_and_approval(self) -> None:
        snapshot = self.provider.inspect(URL, self.config())
        self.assertFalse(snapshot["need_rebase"])
        self.expect_error("auto_rebase_not_needed", self.provider.perform, "rebase", URL, self.config(), snapshot)
        self.fake.mr["detailed_merge_status"] = "need_rebase"
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        snapshot = self.provider.inspect(URL, self.config())
        self.fake.approvals = {"approved_by": [{"user": {"username": "bot"}}]}
        rebase = self.expect_error("auto_not_ready", self.provider.perform, "rebase", URL, self.config(), snapshot)
        self.assertEqual(rebase.details["failed"], ["approved"])
        self.expect_error("auto_not_ready", self.provider.perform, "resolve", URL, self.config(), snapshot, "d1")
        self.assertEqual(self.fake.rebase_calls, []); self.assertEqual(self.fake.resolve_calls, [])

    def test_perform_resolve_opt_in_and_preserves_guard(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        snapshot = self.provider.inspect(URL, self.config())
        self.expect_error("auto_resolve_not_enabled", self.provider.perform, "resolve", URL, self.config(resolve_discussions=False), snapshot, "d1")
        self.assertEqual(self.fake.resolve_calls, [])
        self.expect_error("discussion_resolution_not_atomic", resolve_discussion, self.fake, mr_url=URL, discussion_id="d1", resolved=True, require_approval=True)
        self.assertEqual(self.fake.resolve_calls, [])
        self.assertTrue(self.provider.perform("resolve", URL, self.config(), snapshot, "d1"))
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])
        self.assertTrue(self.fake.discussions["d1"]["notes"][0]["resolved"])
        self.assertEqual(self.provider.inspect(URL, self.config())["threads"], {})

    def test_perform_resolve_rejects_already_resolved_and_changed_thread(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        snapshot = self.provider.inspect(URL, self.config())
        self.assertEqual(snapshot["threads"], {})
        self.expect_error("auto_thread_changed", self.provider.perform, "resolve", URL, self.config(), snapshot, "d1")
        self.assertEqual(self.fake.resolve_calls, [])
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        snapshot = self.provider.inspect(URL, self.config())
        self.fake.discussions["d1"]["notes"][0]["body"] = "changed"
        self.expect_error("auto_threads_changed", self.provider.perform, "resolve", URL, self.config(), snapshot, "d1")
        self.assertEqual(self.fake.resolve_calls, [])

    def test_perform_resolve_detects_concurrent_change_during_put(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        def add_note(disc_id, disc):
            if disc_id == "d1":
                disc["notes"].append({"id": 999, "body": "new", "author": {"username": "reviewer"},
                                      "system": False, "position": None, "resolvable": True, "resolved": True})
        self.fake.on_put_resolve = add_note
        snapshot = self.provider.inspect(URL, self.config())
        changed = self.expect_error("auto_threads_changed", self.provider.perform, "resolve", URL, self.config(), snapshot, "d1")
        self.assertEqual(changed.exit_code, EXIT_UNKNOWN_MUTATION)
        self.assertEqual(self.fake.resolve_calls, [("d1", {"resolved": True})])

    def test_perform_merge_reads_back_merged_and_uses_pinned_sha(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        snapshot = self.provider.inspect(URL, self.config())
        self.assertEqual(snapshot["threads"], {})
        self.assertTrue(self.provider.perform("merge", URL, self.config(), snapshot))
        self.assertEqual(self.fake.merge_calls, [{"sha": SHA1, "squash": True, "should_remove_source_branch": False}]); self.assertEqual(self.fake.mr["state"], "merged")

    def test_perform_merge_refuses_unresolved_not_ready_drift_and_observe(self) -> None:
        self.fake.discussions = {"d1": thread("d1", resolved=False)}
        snapshot = self.provider.inspect(URL, self.config())
        self.expect_error("auto_threads_unresolved", self.provider.perform, "merge", URL, self.config(), snapshot)
        self.assertEqual(self.fake.merge_calls, [])
        self.fake.discussions = {"d1": thread("d1", resolved=True)}
        snapshot = self.provider.inspect(URL, self.config())
        self.fake.approvals = {"approved_by": [{"user": {"username": "bot"}}]}
        err = self.expect_error("auto_not_ready", self.provider.perform, "merge", URL, self.config(), snapshot)
        self.assertIn("approved", err.details["failed"])
        self.fake.approvals = {"approved_by": [{"user": {"username": "reviewer"}}]}
        self.fake.details[7]["status"] = "running"
        err = self.expect_error("auto_not_ready", self.provider.perform, "merge", URL, self.config(), snapshot)
        self.assertIn("ci_passed", err.details["failed"])
        self.fake.details[7]["status"] = "success"; self.fake.mr["sha"] = SHA2
        self.expect_error("auto_head_drift", self.provider.perform, "merge", URL, self.config(), snapshot)
        self.assertEqual(self.fake.merge_calls, [])
        self.fake.mr["sha"] = SHA1
        self.expect_error("auto_observe_only", self.provider.perform, "merge", URL, self.config(observe_only=True), snapshot)
        self.expect_error("auto_disabled", self.provider.perform, "merge", URL, self.config(enabled=False), snapshot)
        self.assertEqual(self.fake.merge_calls, [])
