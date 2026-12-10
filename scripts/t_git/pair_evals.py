"""Standalone offline consumer journeys for the existing sync-pair intent."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .pair_core import DIRECTIONS, PairError


_BASE, _OLD, _NEW = ("1" * 40, "2" * 40, "3" * 40)


def _row(head):
    return {"state": "open", "source_branch": "feature", "target_branch": "main",
            "head_sha": head, "source_sha": head, "target_sha": _BASE, "merge_sha": None,
            "title_sha256": "a" * 64, "body_sha256": "b" * 64, "draft": False}


def _journey(direction, *, equivalent):
    # Import locally: cli imports evals for the standalone entry point.
    from .cli import main

    src, dst = DIRECTIONS[direction]
    snapshot = {src: _row(_NEW), dst: _row(_OLD)}
    calls = cli_calls = writes = 0
    lose_readback = False

    def observe():
        nonlocal calls, lose_readback
        calls += 1
        if lose_readback:
            lose_readback = False
            raise PairError("pair_evidence_unavailable", 3)
        return copy.deepcopy(snapshot)

    def ancestor(old, new):
        return old == new or old == _BASE or (
            not equivalent and (old, new) == (_OLD, _NEW))

    def tree(sha):
        return _BASE if sha == _BASE else _NEW

    def publish(action, before, op_id, mark_attempted):
        nonlocal calls, writes, lose_readback
        if equivalent:
            raise AssertionError("patch equivalence must never authorize publication")
        mark_attempted()
        calls += 1
        writes += 1
        snapshot[dst].update(head_sha=_NEW, source_sha=_NEW)
        lose_readback = True
        raise TimeoutError("fixture lost publication response")

    def forbid_runner(argv):
        raise AssertionError("unexpected live provider call")

    adapter = SimpleNamespace(
        binding={"source_branch": "feature", "target_branch": "main",
                 "direction": direction, "authorize": ["sync-source"]},
        observe=observe, git=SimpleNamespace(ancestor=ancestor, tree=tree), publish=publish)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        args = ["sync-pair", "--config", str(root / "pair.json"), "--op-id", "eval-pair",
                "--state-dir", str(root / "state"), "--log-file", str(root / "eval.jsonl")]

        def invoke(*extra):
            nonlocal cli_calls
            cli_calls += 1
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                exit_code = main([*args, *extra], runner=forbid_runner)
            return exit_code, json.loads(out.getvalue())

        with patch("t_git.pair_adapter.PairAdapter", return_value=adapter):
            code, plan = invoke("--plan")
            if equivalent:
                action = plan.get("action", {})
                next_action = (plan.get("next_actions") or [{}])[0]
                ok = (code == 4 and action.get("relation") == "patch-equivalent"
                      and next_action.get("kind") == "input"
                      and "plan_sha256" not in next_action.get("args", {})
                      and writes == 0 and calls == 1 and cli_calls == 1)
                recovered = None
            elif code == 0 and plan.get("plan_sha256"):
                pin = plan["plan_sha256"]
                apply_code, unknown = invoke("--plan-sha256", pin)
                code, final = invoke("--plan-sha256", pin)
                recovered = (apply_code == 3 and unknown.get("outcome") == "unknown"
                             and code == 0 and final.get("outcome") == "synced")
                ok = recovered and writes == 1 and calls == 6 and cli_calls == 3
            else:
                recovered, ok = False, False
    return {"name": f"pair_{'equivalent_refusal' if equivalent else 'recovery'}_{direction}",
            "ok": ok, "exit": code, "calls": calls, "cliCalls": cli_calls,
            "writes": writes, "recovered": recovered}


def pair_scenarios():
    return [_journey(direction, equivalent=equivalent)
            for direction in DIRECTIONS for equivalent in (True, False)]
