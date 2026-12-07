"""One durable remediation intent over existing GitLab operations."""

from __future__ import annotations

import hashlib
from typing import Any, Callable

from . import SCHEMA_VERSION
from .models import EXIT_BLOCKED, EXIT_INVALID, EXIT_UNKNOWN, EXIT_UNKNOWN_MUTATION, TGitlabError
from .state import StateStore, compute_op_request_digest

Call = Callable[[str, dict[str, Any], str, bool], tuple[dict[str, Any], int]]
MAX_SAFE_ATTEMPTS = 3
DISCUSSION_NOT_ATOMIC = "discussion_resolution_not_atomic"


def _binding(params: dict[str, Any]) -> dict[str, Any]:
    return {key: params[key] for key in ("url", "expected_sha", "profile_sha256", "decisions")}


def _actions(params: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    shared = {"url": params["url"], "expected_sha": params["expected_sha"], "require_approval": True, "plan": False}
    actions = [("resolve", {**shared, "discussion_id": item["id"], "discussion_sha256": item["sha256"],
                            "resolved": True, "unresolve": False}) for item in params["decisions"]["discussions"]]
    actions.extend(("job-retry", {**shared, "job_id": item["id"], "expected_pipeline_id": item["pipeline_id"],
                                 "safe_to_retry": True}) for item in params["decisions"]["jobs"])
    return actions


def _child_id(op_id: str, step: int, attempt: int) -> str:
    digest = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]
    return f"rem-{digest}-{step}-{attempt}"


def _input_action(reason: str, code: int, blockers: list[dict[str, Any]]) -> str:
    codes = {reason, *(item.get("code", "") for item in blockers)}
    if reason == DISCUSSION_NOT_ATOMIC:
        return "resolve_selected_threads_manually_then_start_new_operation"
    if code in (3, 5):
        return "reconcile_original_operation"
    if codes & {"head_drift", "remediation_head_changed", "discussion_changed"}:
        return "review_changed_evidence_and_start_new_operation"
    if any("approval" in item for item in codes):
        return "obtain_required_approval_then_resume"
    if "required_ci_pending" in codes:
        return "wait_for_ci_then_resume"
    return "resolve_reported_blocker"


def run_remediation(store: StateStore, op_id: str, params: dict[str, Any], call: Call) -> tuple[dict[str, Any], int]:
    discussions = params["decisions"]["discussions"]
    actions = _actions(params)
    if params.get("plan"):
        executable = [(command, args) for command, args in actions if command != "resolve"]
        refused = [{"command": "resolve", "discussion_id": item["id"],
                    "reason_code": DISCUSSION_NOT_ATOMIC,
                    "required_action": "resolve_selected_threads_manually_then_start_new_operation"}
                   for item in discussions]
        return {"schema": SCHEMA_VERSION, "command": "remediate-mr", "op_id": op_id, "ok": True,
                "planned": True, "mr_url": params["url"], "expected_sha": params["expected_sha"],
                "actions": [{"command": command, "args": args} for command, args in executable],
                "refused_actions": refused,
                "limits": {"retries_per_selected_job": 1, "pre_action_checks": len(executable), "final_readiness_checks": 1},
                "next_actions": []}, 0
    binding = _binding(params)
    digest = compute_op_request_digest("remediate-mr", binding)
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        if record and (record.get("command") != "remediate-mr" or record.get("request_digest") != digest):
            raise TGitlabError("op_id_request_mismatch", "Remediation operation belongs to different decisions",
                               exit_code=EXIT_INVALID)
        if record and record.get("status") == "completed":
            return {**record["result"], "resumed": True, "cached": True}, 0
        record = store.upsert_operation(op_id, {
            **(record or {}), "command": "remediate-mr", "mode": "composite", "params": params,
            "request_digest": digest, "target": params["url"], "status": "in_progress",
        })
        steps = list(record.get("steps") or [])
        read_number = int(record.get("read_number") or 0)

        def finish(reason: str, code: int, snapshot: dict[str, Any] | None = None,
                   *, mutation_attempted: bool | None = None) -> tuple[dict[str, Any], int]:
            state = "completed" if code == 0 else "unknown" if code in (3, 5) else "blocked"
            blockers = (snapshot or {}).get("blockers", [])
            if not blockers and (snapshot or {}).get("error"):
                error = snapshot["error"]
                blockers = [{"code": error.get("code"), "message": error.get("message"),
                             "detail": error.get("details", {})}]
            out = {"schema": SCHEMA_VERSION, "command": "remediate-mr", "op_id": op_id,
                   "ok": code == 0, "verified": code == 0, "verdict": "ready" if code == 0 else state,
                   "cached": False, "observed_at": (snapshot or {}).get("observed_at"),
                   "mr_url": params["url"], "expected_sha": params["expected_sha"], "reason": reason,
                   "steps": [{key: step[key] for key in ("command", "op_id", "status", "attempt") if key in step}
                             for step in steps],
                   "blockers": blockers,
                   "next_actions": [] if code == 0 else [{"kind": "resume", "args": {"op_id": op_id},
                                      "command": f"t-gitlab resume --op-id {op_id}", "reason": reason}]}
            if mutation_attempted is not None:
                out["mutation_attempted"] = mutation_attempted
            if code:
                out["input"] = {"reason_code": reason, "mr_url": params["url"], "expected_sha": params["expected_sha"],
                                "blockers": out["blockers"], "resume": {"op_id": op_id},
                                "required_action": _input_action(reason, code, blockers)}
            if snapshot is not None:
                out["evidence"] = snapshot.get("evidence")
            store.upsert_operation(op_id, {"status": state, "steps": steps, "result": out,
                                          "result_summary": {"exit_code": code, "reason": reason}})
            return out, code

        if discussions:
            # GitLab exposes no conditional discussion write, so adjacent
            # reads cannot prove the reviewed thread is unchanged at the PUT.
            # Refuse before any provider read or write instead of resolving a
            # concurrently modified thread and reporting unknown afterwards.
            return finish(DISCUSSION_NOT_ATOMIC, EXIT_BLOCKED, {
                "observed_at": None,
                "blockers": [{
                    "code": DISCUSSION_NOT_ATOMIC,
                    "message": "Guarded remediation cannot prove an atomic discussion write.",
                    "detail": {"discussion_ids": [item["id"] for item in discussions],
                               "mutation_attempted": False,
                               "required_action": "resolve_selected_threads_manually_then_start_new_operation"},
                }],
            }, mutation_attempted=False)

        def observe() -> tuple[dict[str, Any], int]:
            nonlocal read_number
            read_number += 1
            store.upsert_operation(op_id, {"read_number": read_number})
            options = {key: params[key] for key in ("url", "expected_sha", "profile_file", "profile_sha256")}
            return call("remediation-overview", options, _child_id(op_id, -1, read_number), False)

        for index, (command, child_params) in enumerate(actions):
            if index < len(steps) and steps[index]["status"] == "completed":
                continue
            existing = steps[index] if index < len(steps) else None
            recovering = bool(existing and existing["status"] == "unknown")
            if not recovering:
                snapshot, code = observe()
                approval_codes = {item.get("code") for item in snapshot.get("blockers", [])
                                  if "approval" in item.get("code", "")}
                if code or approval_codes:
                    return finish("remediation_approval_required" if approval_codes else "remediation_evidence_unavailable",
                                  code or EXIT_BLOCKED, snapshot)
                attempt = int((existing or {}).get("attempt", 0)) + 1
                if existing and not existing.get("no_write"):
                    return finish("remediation_step_unconfirmed", EXIT_UNKNOWN_MUTATION)
                if attempt > MAX_SAFE_ATTEMPTS:
                    return finish("remediation_attempt_budget_exhausted", EXIT_BLOCKED, snapshot)
                step = {"command": command, "op_id": _child_id(op_id, index, attempt),
                        "status": "unknown", "attempt": attempt}
                if existing:
                    steps[index] = step
                else:
                    steps.append(step)
                # Reservation precedes dispatch. A crash can only resume this child.
                store.upsert_operation(op_id, {"steps": steps})
            else:
                step = existing
            result, code = call(command, child_params, step["op_id"], recovering)
            if code == 0 and result.get("verified") is True:
                step.update(status="completed")
                store.upsert_operation(op_id, {"steps": steps})
            else:
                details = result.get("error", {}).get("details", {})
                no_write = isinstance(details, dict) and details.get("mutation_attempted") is False
                step.update(status="blocked" if no_write else "unknown", no_write=no_write)
                reason = result.get("error", {}).get("code") or "remediation_step_unconfirmed"
                return finish(reason, EXIT_BLOCKED if no_write else code if code in (3, 5) else EXIT_UNKNOWN_MUTATION, result)
        snapshot, code = observe()
        if code:
            return finish("remediation_evidence_unavailable", code, snapshot)
        if snapshot.get("ready") is not True or snapshot.get("blockers"):
            return finish("merge_blockers_remaining", EXIT_BLOCKED, snapshot)
        return finish("merge_ready_verified", 0, snapshot)
