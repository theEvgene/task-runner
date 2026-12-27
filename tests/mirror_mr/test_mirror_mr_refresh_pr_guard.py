"""Regression tests for refresh PR identity guards.

Refresh must validate the discussion-map PR number and the exact
``Mirror of <MR URL>`` marker on an existing PR before any branch or PR
write, and must recheck the PR freshly inside ``sync_metadata``.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS = TESTS_DIR.parents[1] / "scripts" / "mirror_mr"
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "dell_lan"))

from mirror_fixture import (BASE_BRANCH, FEATURE_BRANCH, MIRROR_REPO, MR_IID,
                            MR_URL, Workspace, fixture_worker_cwd, git,
                            run)  # noqa: E402
import dell_mirror_refresh as refresh  # noqa: E402
from mirror_mr_common import Stop  # noqa: E402

SHA_SOURCE = "a" * 40
SHA_TARGET = "b" * 40


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def set_mr(ws: Workspace, **changes) -> None:
    state = read_json(ws.gitlab_state)
    state["mrs"][str(MR_IID)].update(changes)
    write_json(ws.gitlab_state, state)


def refresh_cli(ws: Workspace, state_path: Path, receipt_path: Path,
                map_path: Path) -> tuple:
    cmd = [sys.executable, str(SCRIPTS / "mirror_mr.py"), "refresh",
           "--mr", str(MR_IID),
           "--mapping-file", str(ws.mapping), "--shared", str(ws.shared),
           "--mirror-dir", str(ws.mirror), "--queue", str(ws.queue),
           "--key-file", str(ws.key),
           "--lenovo-checkout", fixture_worker_cwd(ws.lenovo),
           "--python", ws.python, "--lenovo-driver-dir", str(SCRIPTS),
           "--state", str(state_path), "--receipt", str(receipt_path),
           "--discussion-map", str(map_path),
           "--fetch-timeout", "0.4", "--poll", "0.05",
           "--github-dir", str(TESTS_DIR), "--discussions", "open"]
    proc = run(cmd, env=ws.env())
    if proc.returncode == 3 and state_path.is_file():
        cli_state = read_json(state_path)
        if cli_state.get("jobId"):
            _, job_proc = ws.run_job(cli_state["jobId"])
            if job_proc.returncode == 0:
                proc = run(cmd, env=ws.env())
    receipt = read_json(receipt_path) if receipt_path.is_file() else None
    return proc, receipt


def snapshot(ws: Workspace, map_path: Path) -> dict:
    return {
        "github": ws.github_state.read_bytes(),
        "map": map_path.read_bytes() if map_path.is_file() else None,
        "remote": git("ls-remote", "--heads", str(ws.github_origin)),
        "local": git("for-each-ref", "--format=%(refname) %(objectname)",
                     "refs/heads", cwd=ws.mirror),
    }


def advance_mr(ws: Workspace) -> None:
    git("checkout", "-q", FEATURE_BRANCH, cwd=ws.lenovo)
    (ws.lenovo / "feature2.txt").write_text("feature2\n", encoding="utf-8")
    git("add", "feature2.txt", cwd=ws.lenovo)
    git("commit", "-qm", "feature2", cwd=ws.lenovo)
    git("push", "-q", "origin", FEATURE_BRANCH, cwd=ws.lenovo)
    new_feature = git("rev-parse", "--verify", FEATURE_BRANCH, cwd=ws.lenovo)
    git("checkout", "-q", BASE_BRANCH, cwd=ws.lenovo)
    (ws.lenovo / "base2.txt").write_text("base2\n", encoding="utf-8")
    git("add", "base2.txt", cwd=ws.lenovo)
    git("commit", "-qm", "base2", cwd=ws.lenovo)
    git("push", "-q", "origin", BASE_BRANCH, cwd=ws.lenovo)
    new_base = git("rev-parse", "--verify", BASE_BRANCH, cwd=ws.lenovo)
    git_state = read_json(ws.gitlab_state)
    git_state["liveTips"][BASE_BRANCH] = new_base
    git_state["mrs"][str(MR_IID)].update({
        "source_sha": new_feature, "target_sha": new_base,
        "title": "Updated title", "description": "Updated description"})
    write_json(ws.gitlab_state, git_state)


class RefreshPrGuardE2ETests(unittest.TestCase):
    def build_with_pr(self) -> tuple:
        ws = Workspace().build()
        self.addCleanup(ws.teardown)
        set_mr(ws, discussions=[{"id": "d1", "notes": [
            {"id": 101, "body": "root body"}]}])
        state_path = ws.root / "guard-state.json"
        receipt_path = ws.root / "guard-receipt.json"
        map_path = ws.root / "guard-map.json"
        proc, receipt = refresh_cli(ws, state_path, receipt_path, map_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(receipt["verdict"], "refreshed")
        mapping = read_json(map_path)
        self.assertEqual(mapping["entities"][0]["github_pr_number"], 1)
        return ws, state_path, receipt_path, map_path

    def assert_refused_without_writes(self, ws, receipt, before, reason,
                                      detail_parts=()) -> None:
        self.assertEqual(receipt["verdict"], "mismatch")
        self.assertEqual(receipt["reason"], reason)
        self.assertIsNone(receipt["prUrl"])
        for part in detail_parts:
            self.assertIn(part, receipt["detail"])
        self.assertEqual(snapshot(ws, ws.root / "guard-map.json"), before)

    def test_replacement_pr_and_missing_pr_rejected_with_zero_writes(self) -> None:
        ws, state_path, receipt_path, map_path = self.build_with_pr()
        advance_mr(ws)
        github = read_json(ws.github_state)
        original = next(iter(github["prs"].values()))
        replacement = dict(
            original, url=("https://github.fixture.invalid/"
                           f"{MIRROR_REPO}/pull/2"),
            number=2, title="Tampered replacement",
            body=f"Mirror of {MR_URL}\n\nSource: replacement\n",
            comments={})
        github["prs"] = {"2": replacement}
        github["nextNumber"] = 3
        write_json(ws.github_state, github)
        before = snapshot(ws, map_path)
        proc, receipt = refresh_cli(ws, state_path, receipt_path, map_path)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assert_refused_without_writes(
            ws, receipt, before, "discussion-map-pr-mismatch",
            ("PR #1", "PR #2"))
        self.assertEqual(read_json(ws.github_state)["prs"], {"2": replacement})

        github = read_json(ws.github_state)
        github["prs"] = {}
        write_json(ws.github_state, github)
        before = snapshot(ws, map_path)
        proc2, receipt2 = refresh_cli(ws, state_path, receipt_path, map_path)
        self.assertEqual(proc2.returncode, 1, proc2.stderr)
        self.assert_refused_without_writes(
            ws, receipt2, before, "discussion-map-pr-mismatch",
            ("PR #1", "no existing PR"))
        self.assertEqual(read_json(ws.github_state)["prs"], {})

    def test_mismatched_marker_rejected_with_zero_writes(self) -> None:
        ws, state_path, receipt_path, map_path = self.build_with_pr()
        advance_mr(ws)
        github = read_json(ws.github_state)
        record = next(iter(github["prs"].values()))
        record["title"] = "Tampered title"
        record["body"] = f"Mirror of {MR_URL}-other\n\nSource: tampered\n"
        write_json(ws.github_state, github)
        before = snapshot(ws, map_path)
        proc, receipt = refresh_cli(ws, state_path, receipt_path, map_path)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assert_refused_without_writes(
            ws, receipt, before, "pr-conflict", ("body marker",))
        self.assertEqual(read_json(ws.github_state)["prs"],
                         {"1": record})


class FakeGithub:
    class GithubError(Exception):
        pass

    def __init__(self, record: dict) -> None:
        self.record = record
        self.calls: list[str] = []

    def find_open_pr(self, repo: str, head: str, base: str) -> dict:
        self.calls.append("find_open_pr")
        return {"url": self.record["url"], "number": self.record["number"]}

    def read_pr(self, url: str) -> dict:
        self.calls.append("read_pr")
        return dict(self.record)

    def create_pr(self, *args, **kwargs):
        self.calls.append("create_pr")
        raise AssertionError("create_pr must not be called")

    def update_pr(self, *args, **kwargs):
        self.calls.append("update_pr")
        raise AssertionError("update_pr must not be called")


def existing_record(**changes) -> dict:
    record = {
        "url": f"https://github.fixture.invalid/{MIRROR_REPO}/pull/1",
        "number": 1, "state": "open", "title": "Old title",
        "body": f"Mirror of {MR_URL}\n\nSource: feature@{SHA_SOURCE}\n",
        "isDraft": False, "headRefName": FEATURE_BRANCH,
        "baseRefName": BASE_BRANCH, "headRefOid": SHA_SOURCE,
        "baseRefOid": SHA_TARGET,
    }
    record.update(changes)
    return record


def metadata_state(**changes) -> dict:
    state = {
        "mrUrl": MR_URL, "sourceBranch": FEATURE_BRANCH,
        "targetBranch": BASE_BRANCH, "sourceSha": SHA_SOURCE,
        "targetSha": SHA_TARGET, "title": "New title",
        "description": "New description", "draft": False, "prUrl": None,
    }
    state.update(changes)
    return state


class SyncMetadataRecheckTests(unittest.TestCase):
    def test_exact_marker_is_required_on_first_line(self) -> None:
        map_data = {"entities": []}
        valid = existing_record()
        refresh.validate_pr_identity(valid, MR_URL, map_data)
        for body in (f"Mirror of {MR_URL} trailing\n\nSource: x\n",
                     f"Intro\nMirror of {MR_URL}\n",
                     f"Mirror of {MR_URL}-other\n\nSource: x\n",
                     f" mirror of {MR_URL}\n", "", f"Mirror of {MR_URL[:-1]}\n"):
            with self.subTest(body=body):
                with self.assertRaises(Stop) as caught:
                    refresh.validate_pr_identity(
                        existing_record(body=body), MR_URL, map_data)
                self.assertEqual(caught.exception.reason, "pr-conflict")
        for record in (existing_record(state="closed"),
                       existing_record(state="merged")):
            with self.assertRaises(Stop) as caught:
                refresh.validate_pr_identity(record, MR_URL, map_data)
            self.assertEqual(caught.exception.reason, "pr-conflict")

    def test_sync_metadata_freshly_rechecks_before_any_write(self) -> None:
        bad_marker = existing_record(body=f"Mirror of {MR_URL} extra\n")
        for state_changes in ({"prUrl": None},
                              {"prUrl": bad_marker["url"]}):
            with self.subTest(state_changes=state_changes):
                github = FakeGithub(bad_marker)
                with self.assertRaises(Stop) as caught:
                    refresh.sync_metadata(
                        github, MIRROR_REPO, metadata_state(**state_changes),
                        {"draft": False}, {"entities": []})
                self.assertEqual(caught.exception.reason, "pr-conflict")
                self.assertIn("read_pr", github.calls)
                self.assertNotIn("create_pr", github.calls)
                self.assertNotIn("update_pr", github.calls)

        exact = existing_record()
        map_data = {"entities": [
            {"github_pr_number": 1, "gitlab_discussion_id": "d1"}]}
        refresh.validate_pr_identity(exact, MR_URL, map_data)
        foreign = {"entities": [{"github_pr_number": 2}]}
        github = FakeGithub(exact)
        with self.assertRaises(Stop) as caught:
            refresh.sync_metadata(github, MIRROR_REPO, metadata_state(),
                                  {"draft": False}, foreign)
        self.assertEqual(caught.exception.reason, "discussion-map-pr-mismatch")
        self.assertIn("read_pr", github.calls)
        self.assertNotIn("update_pr", github.calls)

    def test_sync_metadata_forwards_expected_pr_to_update_pr(self) -> None:
        exact = existing_record()
        updated = existing_record(
            title="New title",
            body=refresh.pr_body(metadata_state()),
        )

        class RecordingGithub(FakeGithub):
            def __init__(self, record):
                super().__init__(record)
                self.update_kwargs = None

            def update_pr(self, repo, url, **kwargs):
                self.calls.append("update_pr")
                self.update_kwargs = kwargs
                return updated

        github = RecordingGithub(exact)
        result = refresh.sync_metadata(
            github, MIRROR_REPO, metadata_state(), {"draft": False},
            {"entities": []})
        self.assertIn("update_pr", github.calls)
        self.assertEqual(github.update_kwargs["expected_pr"], exact)
        self.assertTrue(result["metadataChanged"])


if __name__ == "__main__":
    raise SystemExit(unittest.main())
