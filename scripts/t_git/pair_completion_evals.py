"""Standalone consumer journeys for native pair completion (offline only)."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .pair_contract import PairError

_BASE, _HEAD, _GH, _GL = ("1" * 40, "2" * 40, "3" * 40, "4" * 40)


def _journey(source):
    from .cli import main

    destination = "github" if source == "gitlab" else "gitlab"
    rows = {}
    merges = {"github": _GH, "gitlab": _GL}
    for side, merge in merges.items():
        merged = side == source
        rows[side] = {"url": f"https://{side}.example/pair", "number": 1,
                      "project": "owner/project", "state": "merged" if merged else "open",
                      "source_branch": "feature", "target_branch": "main", "head_sha": _HEAD,
                      "source_sha": None if merged else _HEAD, "target_sha": merge if merged else _BASE,
                      "merge_sha": merge if merged else None, "title_sha256": "a" * 64,
                      "body_sha256": "b" * 64, "draft": False}
    approved = source == "gitlab"
    lose_readback = False
    calls = cli_calls = 0
    writes = []

    def observe():
        nonlocal calls, lose_readback
        calls += 1
        if lose_readback:
            lose_readback = False
            raise PairError("pair_evidence_unavailable", 3)
        return copy.deepcopy(rows)

    def gate(snapshot, side):
        nonlocal calls
        calls += 1
        assert side == destination
        return {"status": "ready" if approved else "waiting_approval",
                "reason": "fixture_ready" if approved else "required_approval_missing",
                "codes": [] if approved else ["approvals_outstanding"]}

    def retain(snapshot, child, store):
        nonlocal calls
        calls += 1
        assert destination == "gitlab" and not approved
        writes.append("retain")
        rows["github"]["source_sha"] = _HEAD

    def submit(action, snapshot, child, reserve):
        nonlocal calls, lose_readback
        calls += 1
        assert approved and action["destination"] == destination
        reserve()
        writes.append("merge")
        rows[destination].update(state="merged", merge_sha=merges[destination],
                                 target_sha=merges[destination])
        if destination == "github":
            lose_readback = True
            raise TimeoutError("fixture lost native response")
        return {"outcome": "reported", "job_id": "fixture-merge-job"}

    auth = ["complete-merge"] + (["restore-source"] if destination == "gitlab" else [])
    adapter = SimpleNamespace(config={"completion": True}, binding={"authorize": auth},
                              observe=observe, completion_gate=gate, retain_original=retain,
                              submit_merge=submit,
                              git=SimpleNamespace(ancestor=lambda old, new: old == new or old == _BASE,
                                                  tree=lambda oid: _BASE if oid == _BASE else _HEAD))

    def forbid_runner(argv):
        raise AssertionError("unexpected live provider call")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        args = ["merge-pair", "--config", str(root / "pair.json"), "--op-id", "eval-completion",
                "--state-dir", str(root / "state"), "--log-file", str(root / "eval.jsonl")]

        def invoke(*extra):
            nonlocal cli_calls
            cli_calls += 1
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                exit_code = main([*args, *extra], runner=forbid_runner)
            return exit_code, json.loads(out.getvalue())

        with patch("t_git.pair_adapter.PairAdapter", return_value=adapter), \
                patch("t_git.pair_complete_io.CompletionAdapter", return_value=adapter):
            code, plan = invoke("--plan")
            if code or not plan.get("plan_sha256") or writes:
                return {"name": f"completion_recovery_{source}", "ok": False, "exit": code,
                        "calls": calls, "cliCalls": cli_calls, "writes": len(writes), "recovered": False}
            pin = plan["plan_sha256"]
            code, first = invoke("--plan-sha256", pin)
            if destination == "gitlab":
                blocked = (code == 1 and first.get("source_preserved") is True
                           and first.get("input", {}).get("reason_code") == "required_approval_missing"
                           and writes == ["retain"])
                approved = True
                expected_writes = ["retain", "merge"]
            else:
                blocked = code == 3 and first.get("outcome") == "unknown" and writes == ["merge"]
                expected_writes = ["merge"]
            code, final = invoke("--plan-sha256", pin)
            recovered = blocked and code == 0 and final.get("merge_completed") is True
            cached_code, cached = invoke("--plan-sha256", pin)
            ok = (recovered and cached_code == 0 and cached.get("cached") is True
                  and writes == expected_writes and cli_calls == 4 and calls <= 18)
    return {"name": f"completion_recovery_{source}", "ok": ok, "exit": code,
            "calls": calls, "cliCalls": cli_calls, "writes": len(writes), "recovered": recovered,
            "manualInputs": 1 if destination == "gitlab" else 0}


def _refusal_journey():
    """A signed pre-submit refusal must release once and resume, never deadlock."""
    from .cli import main
    from .pair_contract import digest

    destination, source = "gitlab", "github"
    rows = {}
    for side, merge in (("github", _GH), ("gitlab", _GL)):
        merged = side == source
        rows[side] = {"url": f"https://{side}.example/pair", "number": 1, "project": "owner/project",
                      "state": "merged" if merged else "open", "source_branch": "feature",
                      "target_branch": "main", "head_sha": _HEAD,
                      "source_sha": None if merged else _HEAD, "target_sha": merge if merged else _BASE,
                      "merge_sha": merge if merged else None, "title_sha256": "a" * 64,
                      "body_sha256": "b" * 64, "draft": False}
    calls = cli_calls = 0
    writes = []
    refused_child = []

    def observe():
        nonlocal calls
        calls += 1
        return copy.deepcopy(rows)

    def gate(snapshot, side):
        nonlocal calls
        calls += 1
        assert side == destination
        return {"status": "ready", "reason": "fixture_ready", "codes": []}

    def retain(snapshot, child, store):
        raise AssertionError("a ready gate never retains the source")

    def submit(action, snapshot, child, reserve):
        nonlocal calls
        calls += 1
        row = snapshot[action["destination"]]
        identity = {"child_op_id": child, "destination": action["destination"], "mr_url": row["url"],
                    "expected_head_sha": action["expected_head_sha"],
                    "expected_target_sha": action["expected_target_sha"],
                    "pair_state_sha256": digest(row)}
        identity["identity_sha256"] = digest(dict(identity))
        reserve(dict(identity))
        if not refused_child:
            refused_child.append(child)
            writes.append("refused")
            return {**identity, "outcome": "refused", "state": "not_started",
                    "reason": "pair_merge_gates_changed", "job_id": None,
                    "mutation_attempted": False}
        assert child != refused_child[0], "a refused child ID must never be reused"
        writes.append("merge")
        rows[destination].update(state="merged", merge_sha=_GL, target_sha=_GL)
        return {"outcome": "reported", "job_id": "fixture-merge-job"}

    adapter = SimpleNamespace(config={"completion": True},
                              binding={"authorize": ["complete-merge", "restore-source"]},
                              observe=observe, completion_gate=gate, retain_original=retain,
                              submit_merge=submit,
                              git=SimpleNamespace(ancestor=lambda old, new: old == new or old == _BASE,
                                                  tree=lambda oid: _BASE if oid == _BASE else _HEAD))

    def forbid_runner(argv):
        raise AssertionError("unexpected live provider call")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        args = ["merge-pair", "--config", str(root / "pair.json"), "--op-id", "eval-refusal",
                "--state-dir", str(root / "state"), "--log-file", str(root / "eval.jsonl")]

        def invoke(*extra):
            nonlocal cli_calls
            cli_calls += 1
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                exit_code = main([*args, *extra], runner=forbid_runner)
            return exit_code, json.loads(out.getvalue())

        with patch("t_git.pair_adapter.PairAdapter", return_value=adapter), \
                patch("t_git.pair_complete_io.CompletionAdapter", return_value=adapter):
            code, plan = invoke("--plan")
            pin = plan.get("plan_sha256")
            if code or not pin or writes:
                return {"name": "completion_refusal_recovery", "ok": False, "exit": code,
                        "calls": calls, "cliCalls": cli_calls, "writes": len(writes), "recovered": False}
            code, first = invoke("--plan-sha256", pin)
            released = (code == 1 and first.get("merge_not_started") is True
                        and first.get("mutation_attempted") is False
                        and first.get("merge_release", {}).get("child_op_id") == refused_child[0]
                        and first.get("merge_attempt") == 1 and writes == ["refused"])
            resume = (first.get("next_actions") or [{}])[0].get("kind") == "resume"
            code, final = invoke("--plan-sha256", pin)
            recovered = (released and resume and code == 0
                         and final.get("merge_completed") is True
                         and final.get("merge_child_op_id") != refused_child[0])
            cached_code, cached = invoke("--plan-sha256", pin)
            ok = (recovered and cached_code == 0 and cached.get("cached") is True
                  and writes == ["refused", "merge"] and cli_calls == 4 and calls <= 14)
    return {"name": "completion_refusal_recovery", "ok": ok, "exit": code,
            "calls": calls, "cliCalls": cli_calls, "writes": len(writes), "recovered": recovered,
            "manualInputs": 0}


def completion_scenarios():
    return [_journey("github"), _journey("gitlab"), _refusal_journey()]
