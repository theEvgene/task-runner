"""Offline propagation of the signed pre-submit merge refusal.

The guarded GitLab owner reports a refusal before its single merge write under
``error.details``. These tests keep that receipt trusted end to end: the pair
adapter must not collapse it into an unreadable provider, the completion
adapter must persist the exact child identity, and the parent state machine
must accept it only when every identity field matches.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from t_git.pair_adapter import PairAdapter
from t_git.pair_complete import _not_started
from t_git.pair_complete_io import CompletionAdapter
from t_git.pair_contract import PRE_SUBMIT_REFUSALS, PairError

SHA = "1" * 40
TARGET = "2" * 40
MR = "https://gitlab.example/group/app/-/merge_requests/7"
CHILD = "pair-merge-0123456789abcdef0123456789abcdef"


def receipt(*, op_id=CHILD, code="pair_merge_gates_changed", mr_url=MR, mutation=False,
            exit_code=1, details=None, job_id="job-1"):
    error = {"code": code, "hint": None,
             "details": {"mr_url": mr_url, "mutation_attempted": mutation,
                         "expected_sha": SHA, "observed_sha": SHA} if details is None else details}
    return {"schema": "t-gitlab/1", "command": "merge-mr", "op_id": op_id, "ok": False,
            "exit_code": exit_code, "error": error, "job_id": job_id}


def row(state="open", head_sha=SHA, target_sha=TARGET):
    return {"url": MR, "number": 7, "project": "group/app", "state": state,
            "source_branch": "feature/a", "target_branch": "main", "head_sha": head_sha,
            "source_sha": head_sha, "target_sha": target_sha, "merge_sha": None,
            "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}


def adapter_with(payload, events=None):
    """Real PairAdapter.gitlab over a fake child runner."""
    events = events if events is not None else []

    def runner(argv):
        events.append(list(argv))
        return 1, json.dumps(payload) + "\n", ""

    adapter = PairAdapter.__new__(PairAdapter)
    adapter.config = {"bridge_target": "lab", "bridge_config": "C:/cfg.json",
                      "profile_file": "C:/profile.json", "profile_sha256": "e" * 64}
    adapter.pair = {"gitlab": {"url": MR, "project": "group/app", "iid": 7, "host": "gitlab.example"}}
    adapter.runner = runner
    adapter.route = {}
    adapter.check_inputs = lambda: None
    adapter.binding = {"authorize": ["complete-merge"], "source_branch": "feature/a",
                       "target_branch": "main"}
    adapter.git = SimpleNamespace(ancestor=lambda old, new: True)
    return adapter, events


class AdapterRefusalTests(unittest.TestCase):
    def test_trusted_refusal_is_returned_not_collapsed_into_unreadable(self):
        for code in sorted(PRE_SUBMIT_REFUSALS):
            with self.subTest(code=code):
                adapter, _ = adapter_with(receipt(code=code))
                call = {"op_id": CHILD, "mr_url": MR, "expected_sha": SHA}
                status, result = adapter.gitlab("merge-mr", ["--op-id", CHILD], refusal=call)
                self.assertEqual(status, 1)
                self.assertEqual(result["error"]["code"], code)
                self.assertEqual(result["error"]["details"]["mutation_attempted"], False)

    def test_untrusted_or_absent_receipt_stays_an_unreadable_provider(self):
        cases = {
            "other operation": receipt(op_id="pair-merge-other"),
            "other mr": receipt(mr_url="https://gitlab.example/group/app/-/merge_requests/8"),
            "mutation claimed": receipt(mutation=True),
            "unknown code": receipt(code="pair_merge_unavailable"),
            "another exit": receipt(exit_code=3),
            "no details": receipt(details={}),
            "not started without flag": receipt(details={"mr_url": MR}),
            "missing receipt": {},
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                adapter, _ = adapter_with(payload)
                call = {"op_id": CHILD, "mr_url": MR, "expected_sha": SHA}
                with self.assertRaises(PairError) as caught:
                    adapter.gitlab("merge-mr", ["--op-id", CHILD], refusal=call)
                self.assertEqual(caught.exception.code, "gitlab_pair_read_unavailable")
                self.assertEqual(caught.exception.exit_code, 3)

    def test_transport_failure_never_becomes_a_not_started_proof(self):
        adapter, _ = adapter_with({})

        def timeout(argv):
            raise TimeoutError("child transport lost")

        adapter.runner = timeout
        with self.assertRaises(TimeoutError):
            adapter.gitlab("merge-mr", ["--op-id", CHILD],
                           refusal={"op_id": CHILD, "mr_url": MR, "expected_sha": SHA})


class CompletionRefusalTests(unittest.TestCase):
    def submit(self, payload):
        events = []
        adapter, _ = adapter_with(payload, events)
        snapshot = {"github": row(), "gitlab": row()}
        completion = CompletionAdapter(adapter)
        action = {"source": "github", "destination": "gitlab", "expected_head_sha": SHA,
                  "expected_target_sha": TARGET, "merge_method": "squash"}

        def reserve(identity=None):
            events.append(["reserved", identity])

        with patch("t_git.pair_complete_io.snapshot_digest", return_value="c" * 64):
            child = completion.submit_merge(action, snapshot, CHILD, reserve)
        return child, action, events

    def test_refusal_persists_identity_before_dispatch_and_proves_not_started(self):
        child, action, events = self.submit(receipt())
        self.assertEqual(events[0][0], "reserved")
        identity = events[0][1]
        self.assertEqual(identity["child_op_id"], CHILD)
        self.assertEqual(identity["mr_url"], MR)
        self.assertEqual(identity["expected_head_sha"], SHA)
        self.assertEqual(child["state"], "not_started")
        self.assertEqual(child["outcome"], "refused")
        self.assertFalse(child["mutation_attempted"])
        self.assertEqual(child["reason"], "pair_merge_gates_changed")
        proof = _not_started(child, CHILD, action, MR)
        self.assertIsNotNone(proof)
        self.assertEqual(proof["child_op_id"], CHILD)
        self.assertEqual(proof["identity_sha256"], identity["identity_sha256"])

    def test_refusal_fingerprint_covers_every_identity_field(self):
        child, action, _ = self.submit(receipt())
        for field, value in (("mr_url", "https://gitlab.example/group/app/-/merge_requests/8"),
                             ("expected_head_sha", TARGET), ("child_op_id", "pair-merge-other"),
                             ("identity_sha256", "d" * 64), ("pair_state_sha256", "d" * 64)):
            with self.subTest(field=field):
                self.assertIsNone(_not_started({**child, field: value}, CHILD, action, MR))

    def test_unproven_receipt_at_completion_level_keeps_the_reservation(self):
        # A receipt that claims a mutation is not a refusal: the adapter must
        # report an unreadable provider while the reservation stays in place, so
        # the parent records unknown and never resubmits the same child.
        events, reservations = [], []
        adapter, _ = adapter_with(receipt(mutation=True), events)
        snapshot = {"github": row(), "gitlab": row()}
        completion = CompletionAdapter(adapter)
        action = {"source": "github", "destination": "gitlab", "expected_head_sha": SHA,
                  "expected_target_sha": TARGET, "merge_method": "squash"}
        with self.assertRaises(PairError) as caught:
            with patch("t_git.pair_complete_io.snapshot_digest", return_value="c" * 64):
                completion.submit_merge(action, snapshot, CHILD,
                                        lambda identity=None: reservations.append(identity))
        self.assertEqual(caught.exception.code, "gitlab_pair_read_unavailable")
        self.assertEqual(len(reservations), 1)
        self.assertEqual(len(events), 1)

    def test_same_mr_with_another_operation_never_reports_not_started(self):
        with self.assertRaises(PairError) as caught:
            self.submit({**receipt(op_id="pair-merge-other"), "mr_url": MR})
        self.assertEqual(caught.exception.code, "gitlab_merge_child_unproven")
        self.assertEqual(caught.exception.exit_code, 3)


if __name__ == "__main__":
    unittest.main()
