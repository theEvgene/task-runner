"""Complete an already half-merged pair using only SHA-guarded native merges.

The adapter owns provider IO and the existing retain-source child journal.
No target push, fabricated PR closure, approval or discussion write is used.
"""

from __future__ import annotations

import hashlib
import re

from .pair_contract import PRE_SUBMIT_REFUSALS, PairError, digest, prove_merged


MERGE_AUTH = "complete-merge"
RETAIN_AUTH = "restore-source"
# A pre-submit refusal never submitted a write, so resuming is safe; the cap
# only bounds how long a provider that keeps refusing can hold this operation.
MAX_MERGE_ATTEMPTS = 8


def _merge_child_id(op_id, attempt):
    """One child ID per merge attempt: a refused child record is terminal."""
    # Existing in-flight reservations used the operation ID alone.
    seed = (f"{op_id}\n{attempt}" if attempt else op_id).encode("utf-8")
    return "pair-merge-" + hashlib.sha256(seed).hexdigest()[:32]


def _not_started(child, child_id, action, mr_url):
    """Prove from a persisted child receipt that no merge write was submitted.

    Only the existing guarded GitLab owner may prove this: its pre-submit
    refusal names the same child operation, the same MR and head, carries the
    identity digest it was reserved with, and states ``mutation_attempted:
    false``. Anything else - an unknown outcome, a transport failure, another
    operation or MR, a missing or non-boolean flag - stays unproven.
    """
    if not isinstance(child, dict):
        return None
    if (child.get("state") != "not_started" or child.get("outcome") != "refused"
            or child.get("child_op_id") != child_id
            or child.get("destination") != action["destination"]
            or child.get("mr_url") != mr_url
            or child.get("expected_head_sha") != action["expected_head_sha"]
            or child.get("expected_target_sha") != action["expected_target_sha"]
            or child.get("mutation_attempted") is not False
            or child.get("reason") not in PRE_SUBMIT_REFUSALS):
        return None
    core = {key: child[key] for key in ("child_op_id", "destination", "mr_url", "expected_head_sha",
                                        "expected_target_sha", "pair_state_sha256") if key in child}
    if (set(core) != {"child_op_id", "destination", "mr_url", "expected_head_sha",
                      "expected_target_sha", "pair_state_sha256"}
            or digest(core) != child.get("identity_sha256")):
        return None
    return {"child_op_id": child_id, "reason": child["reason"], "job_id": child.get("job_id"),
            "expected_head_sha": child["expected_head_sha"],
            "identity_sha256": child["identity_sha256"]}


def candidate(snapshot, git):
    """Conservative proof: the native merge must reproduce the existing tree."""
    merged = [side for side, row in snapshot.items() if row["state"] == "merged"]
    if len(merged) == 2:
        return {**prove_merged(snapshot, git), "candidate": False}
    if len(merged) != 1:
        return {"candidate": False, "reason": "pair_requires_one_merged_provider"}
    source = merged[0]
    destination = "gitlab" if source == "github" else "github"
    left, right = snapshot[source], snapshot[destination]
    result = {"candidate": False, "source": source, "destination": destination,
              "expected_head_sha": right["head_sha"], "expected_target_sha": right["target_sha"],
              "source_merge_sha": left["merge_sha"], "source_target_sha": left["target_sha"],
              "merge_method": "squash", "required_authorize": [MERGE_AUTH] + (
                  [RETAIN_AUTH] if destination == "gitlab" else [])}
    reason = None
    if left["head_sha"] != right["head_sha"] or right["source_sha"] != right["head_sha"]:
        reason = "original_head_conflict"
    elif right["draft"]:
        reason = "pair_destination_draft"
    elif source == "github" and left["source_sha"] not in (None, left["head_sha"]):
        reason = "source_branch_name_conflict"
    elif not git.ancestor(left["merge_sha"], left["target_sha"]):
        reason = "pair_source_merge_unproven"
    elif not (git.ancestor(right["target_sha"], right["head_sha"])
              and git.ancestor(right["target_sha"], left["merge_sha"])):
        reason = "pair_merge_base_conflict"
    else:
        tree = git.tree(right["head_sha"])
        if tree != git.tree(left["merge_sha"]) or tree != git.tree(left["target_sha"]):
            reason = "pair_merge_tree_conflict"
        elif tree == git.tree(right["target_sha"]):
            # Native merge can refuse an empty diff; do not manufacture a commit.
            reason = "pair_merge_empty_diff"
        else:
            result.update(candidate=True, desired_tree=tree, reason="native_merge_candidate")
    if reason:
        result["reason"] = reason
    return result


def gitlab_gate(snapshot, approval):
    """Use the strict remediation overview, not implicit approval guesses."""
    gl = snapshot["gitlab"]
    unavailable = {"status": "blocked", "reason": "approval_evidence_unavailable", "codes": []}
    if (not isinstance(approval, dict) or approval.get("command") != "remediation-overview"
            or approval.get("mr_url") != gl["url"] or approval.get("expected_sha") != gl["head_sha"]
            or approval.get("observed_sha") != gl["head_sha"]):
        return unavailable
    blockers = approval.get("blockers")
    if not isinstance(blockers, list) or any(not isinstance(item, dict)
            or not isinstance(item.get("code"), str) for item in blockers):
        return unavailable
    codes = sorted({item["code"] for item in blockers})
    evidence = approval.get("evidence")
    if not isinstance(evidence, dict):
        return unavailable
    head, rules = evidence.get("head_sha"), evidence.get("approvals")
    if (head != {"expected": gl["head_sha"], "observed": gl["head_sha"], "after_read": gl["head_sha"]}
            or evidence.get("state") != "opened" or evidence.get("draft") is not False
            or not isinstance(rules, dict) or not isinstance(rules.get("required_rules"), list)
            or not isinstance(rules.get("approvers"), list)
            or set(codes) & {"approval_evidence_incomplete", "required_approval_rules_unavailable",
                             "head_drift", "not_open"}):
        return unavailable
    required = rules["required_rules"]
    if any(not isinstance(rule, dict) or type(rule.get("satisfied")) is not bool for rule in required):
        return unavailable
    missing = (any(rule["satisfied"] is False for rule in required)
               or any(item["code"] == "approvals_outstanding" and type(item.get("detail")) is int
                      and item["detail"] > 0 for item in blockers))
    if missing and approval.get("ready") is False:
        return {"status": "waiting_approval", "reason": "required_approval_missing", "codes": codes}
    ci, discussions, native = (evidence.get(key) for key in ("ci", "discussions", "native_mergeability"))
    if (approval.get("ok") is True and approval.get("ready") is True and not codes
            and rules["approvers"] and not missing
            and isinstance(ci, dict) and ci.get("mode") == "strict_profile"
            and isinstance(ci.get("gate"), dict) and ci["gate"].get("verdict") == "passed"
            and isinstance(discussions, dict) and discussions.get("complete") is True
            and isinstance(discussions.get("summary"), dict)
            and discussions["summary"].get("has_unresolved") is False
            and isinstance(native, dict) and native.get("mergeable") is True):
        return {"status": "ready", "reason": "gitlab_gates_verified", "codes": []}
    return {"status": "blocked", "reason": "gitlab_gates_blocked", "codes": codes}


def _same_before(before, current, retained):
    if before == current:
        return True
    gh = before["github"]
    return (retained and gh["state"] == "merged" and gh["source_sha"] is None
            and current == {**before, "github": {**gh, "source_sha": gh["head_sha"]}})


def _after_merge(before, after, action, git, retained):
    source, destination = action["source"], action["destination"]
    expected_source = before[source]
    if retained and source == "github" and expected_source["source_sha"] is None:
        expected_source = {**expected_source, "source_sha": expected_source["head_sha"]}
    if after[source] != expected_source:
        return {"verified": False, "reason": "pair_completed_source_drift"}
    old, new = before[destination], after[destination]
    if new["state"] != "merged":
        return {"verified": False, "reason": "provider_merge_incomplete"}
    for field in ("url", "number", "project", "source_branch", "target_branch", "head_sha",
                  "title_sha256", "body_sha256", "draft"):
        if old.get(field) != new.get(field):
            return {"verified": False, "reason": "pair_completed_destination_drift", "field": field}
    if new["source_sha"] not in (None, old["head_sha"]):
        return {"verified": False, "reason": "pair_completed_destination_drift", "field": "source_sha"}
    if not git.ancestor(old["target_sha"], new["merge_sha"]):
        return {"verified": False, "reason": "pair_completed_base_not_ancestor"}
    proof = prove_merged(after, git)
    if proof["verified"] and any(tree != action["desired_tree"] for row in proof["evidence"].values()
                                 for tree in (row["merge_tree"], row["target_tree"])):
        return {"verified": False, "reason": "pair_completed_tree_drift"}
    return proof


def complete(adapter, op_id, plan_only, plan_sha256, store):
    """Plan/apply/resume under one ID; a reserved merge is never submitted twice."""
    binding = adapter.binding

    def evaluate():
        snapshot = adapter.observe()
        action = candidate(snapshot, adapter.git)
        if action.get("candidate"):
            gate = adapter.completion_gate(snapshot, action["destination"])
            action.update(gate=gate, reason=gate["reason"])
        return {"binding": binding, "snapshot": snapshot, "action": action}

    def receipt(plan, *, snapshot=None, outcome="blocked", exit_code=1, **extra):
        action = plan["action"]
        return {"ok": exit_code == 0, "exit_code": exit_code, "outcome": outcome,
                "snapshot": plan["snapshot"] if snapshot is None else snapshot,
                "action": action, "plan_sha256": digest(plan), "merge_completed": outcome == "merged_verified",
                "mutation_attempted": False, **extra}

    if plan_only:
        plan = evaluate()
        action = plan["action"]
        verified = action.get("verified") is True
        startable = action.get("candidate") is True
        return receipt(plan, outcome="merged_verified" if verified else "planned" if startable else "blocked",
                       exit_code=0 if verified or startable else 1, planned=True)
    if not isinstance(plan_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256):
        raise PairError("pair_plan_sha256_required", 2)
    request = digest({"binding": binding, "plan_sha256": plan_sha256})
    suffix = hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]
    retain_id = "pair-retain-" + suffix
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        if record:
            if record.get("command") != "merge-pair" or record.get("request_digest") != request:
                raise PairError("operation_request_conflict")
            plan = record["plan"]
            if digest(plan) != plan_sha256 or plan["binding"] != binding:
                raise PairError("saved_plan_conflict")
            if record.get("status") == "completed":
                return {**record["result"], "cached": True}
        else:
            plan = evaluate()
            if digest(plan) != plan_sha256:
                raise PairError("pair_plan_stale")
            action = plan["action"]
            if action.get("candidate") and binding.get("authorize") != action["required_authorize"]:
                raise PairError("pair_merge_authorization_required", 2)
            record = {"command": "merge-pair", "request_digest": request, "plan": plan,
                      "status": "planned", "retention_reserved": False, "merge_reserved": False,
                      "merge_attempt": 0, "merge_child": None, "merge_release": None}
            store.upsert_operation(op_id, record)
        action, before = plan["action"], plan["snapshot"]

        def merge_child_id():
            return _merge_child_id(op_id, record.get("merge_attempt") or 0)

        def save(outcome, code, *, observed=None, reason=None, **extra):
            result = receipt(plan, snapshot=observed, outcome=outcome, exit_code=code,
                             mutation_attempted=record["retention_reserved"] or record["merge_reserved"],
                             retention_child_op_id=retain_id if record["retention_reserved"] else None,
                             merge_child_op_id=merge_child_id() if record["merge_reserved"] else None,
                             merge_child=record.get("merge_child"),
                             merge_attempt=record.get("merge_attempt") or 0,
                             merge_release=record.get("merge_release"), **extra)
            result.update(snapshot=observed, planned_snapshot=before)
            if reason:
                result["action"] = {**action, "reason": reason}
            store.upsert_operation(op_id, {"status": "completed" if code == 0 else outcome,
                                           "result": result})
            return result

        def release(child):
            """Release one proven not-started attempt, once, keeping its identity."""
            proof = _not_started(child, merge_child_id(), action, before["gitlab"]["url"])
            if proof is None:
                return None
            attempt = (record.get("merge_attempt") or 0) + 1
            record.update(merge_reserved=False, merge_attempt=attempt, merge_release=proof)
            store.upsert_operation(op_id, {"merge_reserved": False, "status": "planned",
                                           "merge_attempt": attempt, "merge_release": proof})
            return proof

        try:
            current = adapter.observe()
            if record["merge_reserved"]:
                released = release(record.get("merge_child"))
                if released is None:
                    proof = _after_merge(before, current, action, adapter.git, record["retention_reserved"])
                    return save("merged_verified" if proof["verified"] else "unknown",
                                0 if proof["verified"] else 3, observed=current,
                                reason=proof["reason"], proof=proof)
            if not _same_before(before, current, record["retention_reserved"]):
                return save("conflict", 4, observed=current, reason="pair_plan_stale")
            if not action.get("candidate"):
                return save("merged_verified" if action.get("verified") else "blocked",
                            0 if action.get("verified") else 1, observed=current)
            gate = adapter.completion_gate(current, action["destination"])
            if adapter.observe() != current:
                return save("conflict", 4, reason="pair_plan_stale")
            if gate["status"] == "waiting_approval":
                if current["github"]["source_sha"] is None:
                    if not record["retention_reserved"]:
                        store.upsert_operation(op_id, {"retention_reserved": True, "status": "in_progress"})
                        record["retention_reserved"] = True
                    # Reuse the exact child ID. Its journal allows an unstarted
                    # create or readback, never a repeated attempted POST.
                    adapter.retain_original(current, retain_id, store)
                    current = adapter.observe()
                    if (not _same_before(before, current, True)
                            or current["github"]["source_sha"] != before["github"]["head_sha"]):
                        return save("unknown", 3, observed=current, reason="pair_retention_unconfirmed", gate=gate)
                return save("blocked", 1, observed=current, reason=gate["reason"], gate=gate,
                            source_preserved=True)
            if record["retention_reserved"] and current["github"]["source_sha"] is None:
                # Do not begin a merge while a possible create is unresolved.
                # A current exact ref readback can settle it on the next resume.
                return save("unknown", 3, observed=current, reason="pair_retention_unconfirmed", gate=gate)
            if gate["status"] != "ready":
                return save("blocked", 1, observed=current, reason=gate["reason"], gate=gate)
            if (record.get("merge_attempt") or 0) >= MAX_MERGE_ATTEMPTS:
                return save("blocked", 1, observed=current, reason="pair_merge_attempt_limit")
            # The native endpoint checks the expected head atomically. The
            # target is freshly observed, never force-updated. Native policy
            # handles concurrent protection changes; readback proves trees.
            def reserve(identity=None):
                if isinstance(identity, dict):
                    # Persist the exact child identity with the reservation, so a
                    # crash before the child receipt is still attributable.
                    record["merge_child"] = identity
                    store.upsert_operation(op_id, {"merge_reserved": True, "status": "in_progress",
                                                   "merge_child": identity})
                else:
                    store.upsert_operation(op_id, {"merge_reserved": True, "status": "in_progress"})
                record["merge_reserved"] = True

            try:
                child = adapter.submit_merge(action, current, merge_child_id(), reserve)
            except Exception as error:
                if not record["merge_reserved"]:
                    raise
                child = {"outcome": "unknown", "reason": getattr(error, "code", "merge_response_unavailable")}
            if not record["merge_reserved"]:
                raise PairError("pair_merge_dispatch_not_started", 3)
            record["merge_child"] = child
            store.upsert_operation(op_id, {"merge_child": child})
            released = release(child)
            if released is not None:
                # The owner proved it stopped before the single write. Release
                # this attempt once and report it; a later resume uses a new
                # child ID instead of deadlocking on the refused one.
                return save("blocked", 1, observed=current, reason=released["reason"],
                            merge_not_started=True)
            after = adapter.observe()
            proof = _after_merge(before, after, action, adapter.git, record["retention_reserved"])
            return save("merged_verified" if proof["verified"] else "unknown", 0 if proof["verified"] else 3,
                        observed=after, reason=proof["reason"], proof=proof)
        except Exception as error:
            if record["retention_reserved"] or record["merge_reserved"]:
                return save("unknown", 3, observed=locals().get("after", locals().get("current")),
                            reason=getattr(error, "code", "pair_completion_readback_unavailable"))
            raise
