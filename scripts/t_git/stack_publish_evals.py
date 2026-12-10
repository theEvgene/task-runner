"""Offline stack-publication journeys: authorization and stale-lease refusal.

Each scenario drives the durable journal core without a provider, transport,
remote, or credential. Only observable outcomes and call counts are reported.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from t_gitlab.state import StateStore

from . import stack_publish
from .errors import TGitError
from .pair_contract import digest


def _plan():
    steps = [{
        "ref": "refs/heads/a", "parent_ref": "refs/heads/main",
        "expected_target_sha": "3" * 40, "expected_old_sha": "2" * 40,
        "new_sha": "4" * 40, "tree_before": "5" * 40, "tree_after": "6" * 40,
        "changed": True,
        "providers": {side: {"url": f"https://example.invalid/{side}",
                             "source_branch": "a", "expected_old_sha": "2" * 40}
                      for side in ("github", "gitlab")},
    }]
    body = {"pair_evidence_sha256": "7" * 64, "artifact_sha256": "8" * 64,
            "steps": steps, "unselected_descendants": []}
    return {**body, "publication_plan_sha256": digest(body)}


class _Owner:
    def __init__(self, source_sha):
        self.source_sha = source_sha
        self.writes = 0

    def observe(self, ref):
        return {side: {"state": "open", "source_sha": self.source_sha,
                       "target_sha": "3" * 40}
                for side in stack_publish.SIDES}

    def publish(self, *args, **kwargs):
        self.writes += 1
        raise AssertionError("a stale lease must never reach a provider")


def _authorization_case():
    intent = {"artifact_sha256": "8" * 64, "authorize": []}
    calls = 0

    def runner(argv):
        nonlocal calls
        calls += 1
        raise AssertionError("no provider call before authorization")

    try:
        stack_publish.publish(intent, runner, op_id="stack-eval-2",
                              plan_sha256="a" * 64)
    except TGitError as error:
        return {"name": "stack_publish_authorization_refused",
                "ok": error.code == "stack_publish_authorization_required" and calls == 0,
                "exit": error.exit_code, "calls": calls}
    return {"name": "stack_publish_authorization_refused", "ok": False, "exit": 0,
            "calls": calls}


def _stale_lease_case():
    plan = _plan()
    owner = _Owner("9" * 40)
    intent = {"artifact_sha256": "8" * 64, "authorize": ["publish-rewrite"]}
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "state")
        result = stack_publish.execute_plan(intent, {}, plan, owner, store, "stack-eval-3")
        record = store.get_operation("stack-eval-3")
    code = (result.get("error") or {}).get("code")
    return {"name": "stack_publish_stale_lease_refused",
            "ok": (result.get("exit_code") == 4 and code == "stack_publish_stale_child"
                   and owner.writes == 0 and record.get("status") != "published"),
            "exit": result.get("exit_code"), "calls": 0}


def stack_scenarios():
    return [_authorization_case(), _stale_lease_case()]
