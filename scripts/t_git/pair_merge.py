"""Pinned merge evidence and create-only source retention recovery."""
from __future__ import annotations

import hashlib
import re

from . import retain_source
from .pair_core import PairError, digest, merge_assessment


def _same_snapshot(pinned, current, *, recovering):
    """Allow only the exact missing-to-original-head restoration on recovery."""
    if pinned == current:
        return True
    gh = pinned["github"]
    if not recovering or gh["source_sha"] is not None:
        return False
    expected = {**pinned, "github": {**gh, "source_sha": gh["head_sha"]}}
    return current == expected


def _same_plan(pinned, current, *, recovering):
    return (pinned["binding"] == current["binding"]
            and pinned["action"] == current["action"]
            and _same_snapshot(pinned["snapshot"], current["snapshot"], recovering=recovering))


def _receipt(plan):
    action = plan["action"]
    verified = bool(action.get("verified"))
    return {"ok": verified, "exit_code": 0 if verified else 1,
            "outcome": "merged_verified" if verified else "blocked",
            "snapshot": plan["snapshot"], "action": action,
            "plan_sha256": digest(plan), "merge_completed": verified}


def _retention_verified(output, pinned, child):
    """A retained branch is a terminal operation receipt, not a merge."""
    if not isinstance(output, dict):
        return False
    result = output.get("source_retention")
    snapshot = output.get("snapshot")
    gh = pinned["snapshot"]["github"]
    return (isinstance(result, dict) and result.get("ok") is True
            and result.get("outcome") == "source_preserved"
            and result.get("op_id") == child
            and result.get("expected_head_sha") == gh["head_sha"]
            and result.get("observed_sha") == gh["head_sha"]
            and result.get("source_branch") == gh["source_branch"]
            and result.get("github_pr") == gh["url"]
            and result.get("gitlab_mr") == pinned["snapshot"]["gitlab"]["url"]
            and output.get("child_op_id") == child
            and output.get("merge_completed") is False
            and output.get("exit_code") == 1
            and isinstance(snapshot, dict)
            and _same_snapshot(pinned["snapshot"], snapshot, recovering=True)
            and snapshot["github"]["source_sha"] == gh["head_sha"])


def merge(adapter, op_id, plan_only, plan_sha256, store):
    def evaluate():
        snapshot = adapter.observe()
        gh, gl = snapshot["github"], snapshot["gitlab"]
        approval = adapter.approval(snapshot) if gh["state"] == "merged" and gl["state"] == "open" else None
        return {"binding": adapter.binding, "snapshot": snapshot,
                "action": merge_assessment(snapshot, adapter.git, approval)}

    if plan_only:
        return {**_receipt(evaluate()), "planned": True, "mutation_attempted": False}
    if not isinstance(plan_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256):
        raise PairError("pair_plan_sha256_required", 2)
    request = digest({"binding": adapter.binding, "plan_sha256": plan_sha256})
    child = "pair-retain-" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]
    with store.operation_lock(op_id):
        old = store.get_operation(op_id)
        if old and (old.get("command") != "merge-pair" or old.get("request_digest") != request):
            raise PairError("operation_request_conflict")
        recovering = bool((old or {}).get("child_op_id"))
        if old:
            pinned = old["plan"]
            if (digest(pinned) != plan_sha256 or pinned["binding"] != adapter.binding
                    or pinned["snapshot"] != old["snapshot"]
                    or (recovering and old["child_op_id"] != child)):
                raise PairError("saved_plan_conflict")
            if old.get("status") == "completed":
                return {**old["result"], "cached": True}
            if recovering and _retention_verified(old.get("result"), pinned, child):
                return {**old["result"], "plan_sha256": plan_sha256, "cached": True}
        else:
            pinned = evaluate()
            if digest(pinned) != plan_sha256:
                raise PairError("pair_plan_stale")
            store.upsert_operation(op_id, {"command": "merge-pair", "request_digest": request,
                                           "snapshot": pinned["snapshot"], "plan": pinned, "status": "planned"})

        action = pinned["action"]
        gh, gl = pinned["snapshot"]["github"], pinned["snapshot"]["gitlab"]
        output = _receipt(pinned)
        output["mutation_attempted"] = recovering

        def unknown():
            # The child may already have created the ref. Preserve its identity
            # and the original plan; next time reuse the child's own journal.
            output.update(outcome="unknown", exit_code=3, child_op_id=child,
                          mutation_attempted=True)
            store.upsert_operation(op_id, {"status": "unknown", "result": output})
            return output

        try:
            current = evaluate()
        except Exception:
            if recovering:
                return unknown()
            raise
        if not _same_plan(pinned, current, recovering=recovering):
            raise PairError("pair_plan_stale")
        if not action.get("restore_source"):
            store.upsert_operation(op_id, {"status": "completed" if output["ok"] else "blocked", "result": output})
            return output
        if adapter.config.get("authorize") != ["restore-source"]:
            raise PairError("pair_restore_authorization_required", 2)
        try:
            fresh_plan = evaluate()
        except Exception:
            if recovering:
                return unknown()
            raise
        if not _same_plan(pinned, fresh_plan, recovering=recovering):
            raise PairError("pair_plan_stale")

        store.upsert_operation(op_id, {"status": "in_progress", "child_op_id": child})
        output.update(child_op_id=child, mutation_attempted=True)
        try:
            result, code = retain_source.retain(
                {"schema": retain_source.SCHEMA, "github_pr": gh["url"], "gitlab_mr": gl["url"],
                 "mapping_file": adapter.config["mapping_file"], "source_branch": gh["source_branch"],
                 "expected_head_sha": gh["head_sha"], "authorize": ["restore-source"]},
                op_id=child, runner=adapter.runner, state_dir=str(store.dir))
            output["source_retention"] = result
            output["exit_code"] = 1 if code == 0 else code
            if code == 3:
                return unknown()
            output["snapshot"] = adapter.observe()
            if code == 0 and not _retention_verified(output, pinned, child):
                return unknown()
            if not _same_snapshot(pinned["snapshot"], output["snapshot"], recovering=True):
                # An occupied source name is an explicit conflict, not a
                # successful restoration; other drift cannot settle the plan.
                if code != 4 or result.get("outcome") != "source_branch_name_conflict":
                    return unknown()
        except Exception:
            return unknown()
        store.upsert_operation(op_id, {"status": "blocked", "result": output})
        return output
