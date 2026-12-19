"""Offline live and bridge retry-action tests for `t-gitlab transfer-review`."""

from __future__ import annotations

import hashlib
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from test_transfer_review_identity import IdentityAPI, note_discussion
from test_transfer_review_live import _comment, _meta, _reply
from transfer_review_fakes import MR_URL, SHA_A, cli, comment, common, write_snapshot
from t_gitlab.bridge_runner import fetch_and_reconcile_job
from t_gitlab.models import EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN_MUTATION
from t_gitlab.state import StateStore, compute_op_request_digest


def _state_record(root: Path, op_id: str) -> dict:
    return StateStore(root / "state").get_operation(op_id) or {}


cli_args = cli


def _live_api(): return IdentityAPI(lines=["one", "two", "three"])


def _live_run(state):
    def run(cmd, **kw):
        return CompletedProcess(cmd, 0, json.dumps(state["meta"] if cmd[1] == "pr" else state["pages"]).encode(), b"")
    return patch("t_gitlab.transfer_review_input.subprocess.run", side_effect=run)


def _live_state(body2="Второй"):
    return {"meta": _meta(), "pages": [[
        _comment(101, line=2), _comment(102, line=3, body=body2),
        _reply(201, 101, "owner", "Согласовано", "2026-12-15T10:00:00Z"),
        _reply(202, 102, "owner", "Согласовано", "2026-12-15T10:01:00Z"),
    ]]}


class TransferReviewLiveRetryEvidenceTests(unittest.TestCase):
    def _partial(self, root, api, state):
        args = ["transfer-review", "--pr", "27", "--repo", "org/svc", "--apply", "--op-id", "op-live", *common(root)]
        api.fail_post_at = 2
        with _live_run(state): code, out = cli_args(args, api)
        self.assertEqual(code, EXIT_UNKNOWN_MUTATION, out)
        return args, _state_record(root, "op-live"), out

    def _assert_rejected(self, root, api, state, args, before):
        attempts, discs = api.post_attempts, len(api.discussions)
        with _live_run(state): code, out = cli_args(args, api)
        self.assertEqual((code, out.get("error", {}).get("code")), (EXIT_INVALID, "op_id_request_mismatch"), out)
        self.assertEqual((api.post_attempts, len(api.discussions)), (attempts, discs))
        after = _state_record(root, "op-live")
        for key in ("pre_write", "mr_url", "status"):
            self.assertEqual(after[key], before[key])
        self.assertNotEqual(after["status"], "completed")

    def test_live_partial_retry_rejects_body_and_empty_drift(self):
        for name, mutate in (("body", lambda s: s.update(_live_state("Изменённый текст"))),
                             ("empty", lambda s: s.update(pages=[]))):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root, api, state = Path(tmp), _live_api(), _live_state()
                args, before, _out = self._partial(root, api, state)
                mutate(state)
                self._assert_rejected(root, api, state, args, before)

    def test_live_noop_retry_rejects_actor_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, api, state = Path(tmp), _live_api(), _live_state()
            args, before, _out = self._partial(root, api, state)
            api.user = {"id": 10, "username": "other-user"}
            for disc in api.discussions:
                disc["notes"][0]["author"] = dict(api.user)
            api.discussions.append(note_discussion("d-102", 102, "Второй", line=3, author="other-user", author_id=10))
            self._assert_rejected(root, api, state, args, before)

    def test_live_partial_unchanged_retry_posts_missing_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, api, state = Path(tmp), _live_api(), _live_state()
            args, before, first = self._partial(root, api, state)
            self.assertEqual((api.post_attempts, api.successful_posts, len(api.discussions)), (2, 1, 1))
            action = first["next_actions"][0]
            self.assertEqual(action["kind"], "retry")
            self.assertEqual(action["args"]["op_id"], "op-live")
            self.assertEqual(action["args"]["repo"], "org/svc")
            self.assertEqual(action["args"]["url"], MR_URL)
            self.assertEqual(action["args"]["expected_sha"], SHA_A)
            self.assertNotIn("input_file", action["args"])
            tokens = shlex.split(action["command"])
            self.assertEqual(tokens[:2], ["t-gitlab", "transfer-review"])
            self.assertEqual(tokens[tokens.index("--op-id") + 1], "op-live")
            self.assertEqual(tokens[tokens.index("--repo") + 1], "org/svc")
            self.assertEqual(tokens[tokens.index("--url") + 1], MR_URL)
            self.assertEqual(tokens[tokens.index("--expected-sha") + 1], SHA_A)
            self.assertNotIn("--input-file", tokens)
            with _live_run(state): code, out = cli_args([*tokens[1:], *common(root)], api)
            self.assertEqual(code, EXIT_OK, out)
            self.assertEqual(out["op_id"], "op-live")
            self.assertEqual((api.post_attempts, api.successful_posts, len(api.discussions)), (3, 2, 2))
            after = _state_record(root, "op-live")
            self.assertEqual((after["pre_write"], after["mr_url"], after["status"]), (before["pre_write"], before["mr_url"], "completed"))


class TransferReviewBridgeRetryRewriteTests(unittest.TestCase):
    def _seed_bridge_record(
        self,
        root: Path,
        op_id: str,
        params: dict,
        *,
        destination: str = MR_URL,
        expected_sha: str = SHA_A,
    ) -> StateStore:
        store = StateStore(root / "state")
        pre_write = {
            "destination": {"mr_url": destination},
            "mr_url": destination,
            "expected_sha": expected_sha,
            "actor": "reviewer-dev",
            "actor_id": 9,
            "approved_rows": [
                {"comment": "C1", "action": "transfer_verbatim", "body": "Текст", "path": "src/app.py", "new_line": 1}
            ],
            "baseline_complete": True,
        }
        store.upsert_operation(
            op_id,
            {
                "command": "transfer-review",
                "mode": "bridge",
                "op_id": op_id,
                "params": params,
                "request_digest": compute_op_request_digest("transfer-review", params),
                "status": "submitted",
                "job_id": "b" * 32,
                "staged_files": [],
                "pre_write": pre_write,
            },
        )
        return store

    def _partial_receipt(self, *, mr_url: str | None = MR_URL, expected_sha: str | None = SHA_A,
                         action: dict | None = None) -> dict:
        receipt = {
            "schema": "t-gitlab/1",
            "command": "transfer-review",
            "ok": False,
            "partial": True,
            "applied": True,
            "pr": 27,
            "mr_url": mr_url,
            "expected_sha": expected_sha,
            "exit_code": EXIT_UNKNOWN_MUTATION,
            "error": {"code": "transfer_review_partial", "message": "1 approved comment(s) still need a retry"},
            "next_actions": [action or {
                "kind": "retry",
                "command": "t-gitlab transfer-review --pr 27 --apply --input-file R:/share/t-gitlab-staging/old.json",
                "reason": "old Lenovo-side retry action",
                "args": {},
            }],
        }
        if mr_url is None:
            receipt.pop("mr_url", None)
        if expected_sha is None:
            receipt.pop("expected_sha", None)
        return receipt

    def _fetch(self, store: StateStore, root: Path, op_id: str, receipt: dict) -> tuple[dict, int]:
        payload = {"status": "completed", "exit_code": 0, "stdout": json.dumps(receipt)}
        with patch("t_gitlab.bridge_runner.bridge.fetch_result", return_value=payload):
            return fetch_and_reconcile_job(
                job_id="b" * 32,
                op_id=op_id,
                cfg={"queue_dir": str(root / "queue"), "wait": 1, "poll": 1},
                store=store,
                key=b"test",
            )

    def test_dell_rewrites_bridge_live_retry_with_pinned_override_destination_and_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            op_id = "op-bridge-live"
            target = MR_URL.replace("/27", "/26")
            params = {
                "pr": 27, "repo": "org/svc", "plan": False, "apply": True,
                "url": target, "expected_sha": SHA_A,
                "input_file": "R:/share/t-gitlab-staging/live.json",
                "input_file_prestaged": True,
                "input_file_dell": str(root / "cleaned-staged-live.json"),
                "input_sha256": "a" * 64,
            }
            store = self._seed_bridge_record(root, op_id, params, destination=target)
            old_action = {
                "kind": "retry",
                "command": (
                    f"t-gitlab transfer-review --pr 27 --apply --op-id {op_id} "
                    f"--input-file R:/share/t-gitlab-staging/live.json --input-sha256 {'a' * 64} "
                    f"--repo org/svc --url {MR_URL} --expected-sha {SHA_A}"
                ),
                "reason": "stale Lenovo action used marker destination/staged file",
                "args": {"url": MR_URL, "input_file": "R:/share/t-gitlab-staging/live.json"},
            }
            result, code = self._fetch(
                store, root, op_id, self._partial_receipt(mr_url=target, action=old_action)
            )
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, result)
            action = result["next_actions"][0]
            self.assertEqual(action["kind"], "retry")
            self.assertEqual(
                action["args"],
                {"pr": 27, "apply": True, "op_id": op_id, "repo": "org/svc", "url": target, "expected_sha": SHA_A},
            )
            tokens = shlex.split(action["command"])
            self.assertEqual(tokens[tokens.index("--op-id") + 1], op_id)
            self.assertEqual(tokens[tokens.index("--repo") + 1], "org/svc")
            self.assertEqual(tokens[tokens.index("--url") + 1], target)
            self.assertEqual(tokens[tokens.index("--expected-sha") + 1], SHA_A)
            self.assertNotIn("--input-file", tokens)
            self.assertNotIn("--input-sha256", tokens)
            self.assertNotIn("R:/share", action["command"])
            stored = _state_record(root, op_id)
            self.assertEqual(stored["result"]["next_actions"], result["next_actions"])

    def test_dell_rewrites_bridge_file_retry_with_original_dell_digest_and_resume_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            op_id = "op-bridge-file"
            snapshot = write_snapshot(root, [comment("C1", "Текст", 1, "Согласовано")])
            digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            params = {
                "pr": 27, "repo": "org/svc", "plan": False, "apply": True,
                "url": MR_URL, "expected_sha": SHA_A,
                "input_file": str(snapshot), "input_sha256": digest,
            }
            store = self._seed_bridge_record(root, op_id, params)
            old_action = {
                "kind": "retry",
                "command": (
                    f"t-gitlab transfer-review --pr 27 --apply --op-id {op_id} "
                    f"--input-file R:/share/t-gitlab-staging/staged.json --input-sha256 {digest} "
                    f"--repo org/svc --url {MR_URL} --expected-sha {SHA_A}"
                ),
                "reason": "Lenovo action referenced the staged transport path",
                "args": {"input_file": "R:/share/t-gitlab-staging/staged.json", "input_sha256": digest},
            }
            result, code = self._fetch(store, root, op_id, self._partial_receipt(action=old_action))
            self.assertEqual(code, EXIT_UNKNOWN_MUTATION, result)
            action = result["next_actions"][0]
            self.assertEqual(action["kind"], "retry")
            self.assertEqual(action["args"]["op_id"], op_id)
            self.assertEqual(Path(action["args"]["input_file"]).resolve(), snapshot.resolve())
            self.assertEqual(action["args"]["input_sha256"], digest)
            self.assertEqual(action["args"]["repo"], "org/svc")
            self.assertEqual(action["args"]["url"], MR_URL)
            self.assertEqual(action["args"]["expected_sha"], SHA_A)
            tokens = shlex.split(action["command"])
            self.assertEqual(Path(tokens[tokens.index("--input-file") + 1]).resolve(), snapshot.resolve())
            self.assertEqual(tokens[tokens.index("--input-sha256") + 1], digest)
            self.assertNotIn("R:/share", action["command"])

            snapshot.write_bytes(snapshot.read_bytes() + b" ")
            fallback, code2 = self._fetch(store, root, op_id, self._partial_receipt(action=old_action))
            self.assertEqual(code2, EXIT_UNKNOWN_MUTATION, fallback)
            fallback_action = fallback["next_actions"][0]
            self.assertEqual(fallback_action["kind"], "resume")
            self.assertEqual(fallback_action["command"], f"t-gitlab resume --op-id {op_id}")
            self.assertEqual(fallback_action["args"], {"op_id": op_id})
            self.assertNotIn("--input-file", fallback_action["command"])
            self.assertNotIn("--url", fallback_action["command"])
            stored = _state_record(root, op_id)
            self.assertEqual(stored["result"]["next_actions"], fallback["next_actions"])

    def test_bridge_retry_rewrite_offers_resume_when_binding_missing_or_conflicting(self) -> None:
        cases = [
            (
                "missing-binding",
                {"pr": 27, "plan": False, "apply": True, "url": None, "expected_sha": None,
                 "input_file": "R:/share/t-gitlab-staging/live.json", "input_file_prestaged": True,
                 "input_sha256": "a" * 64},
                MR_URL, MR_URL, None, None,
            ),
            (
                "conflicting-pinned-identity",
                {"pr": 27, "repo": "org/svc", "plan": False, "apply": True,
                 "url": MR_URL.replace("/27", "/26"), "expected_sha": SHA_A,
                 "input_file": "R:/share/t-gitlab-staging/live.json", "input_file_prestaged": True,
                 "input_sha256": "a" * 64},
                MR_URL.replace("/27", "/26"), MR_URL, SHA_A, SHA_A,
            ),
        ]
        for name, params, destination, receipt_url, frozen_sha, receipt_sha in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                op_id = f"op-{name}"
                store = self._seed_bridge_record(
                    root, op_id, params,
                    destination=destination,
                    expected_sha=frozen_sha or SHA_A,
                )
                result, code = self._fetch(
                    store, root, op_id,
                    self._partial_receipt(mr_url=receipt_url, expected_sha=receipt_sha),
                )
                self.assertEqual(code, EXIT_UNKNOWN_MUTATION, result)
                action = result["next_actions"][0]
                self.assertEqual(action["kind"], "resume")
                self.assertEqual(action["command"], f"t-gitlab resume --op-id {op_id}")
                self.assertEqual(action["args"], {"op_id": op_id})
                self.assertNotIn("--apply", action["command"])
