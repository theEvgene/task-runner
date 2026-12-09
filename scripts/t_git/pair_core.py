"""Deterministic pair policy, exact Git evidence and durable source-sync steps.

No network, provider authentication, or state implementation lives here. The
adapter supplies existing provider readers, delivery and StateStore.
"""

from __future__ import annotations

import hashlib
import json
import re

from .errors import TGitError
from .pair_history import history_assessment

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FIELDS = ("title_sha256", "body_sha256", "draft")
DIRECTIONS = {"github-to-gitlab": ("github", "gitlab"), "gitlab-to-github": ("gitlab", "github")}


class PairError(ValueError):
    def __init__(self, code, exit_code=4, **details):
        super().__init__(code)
        self.code, self.exit_code, self.details = code, exit_code, details


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _valid_sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def check_pair(snapshot, *, source_branch, target_branch):
    if not isinstance(snapshot, dict) or set(snapshot) != {"github", "gitlab"}:
        raise PairError("pair_evidence_unavailable", 3)
    for side, row in snapshot.items():
        if not isinstance(row, dict) or row.get("state") not in ("open", "merged"):
            raise PairError("pair_evidence_unavailable", 3, side=side)
        if (row.get("source_branch") != source_branch or row.get("target_branch") != target_branch
                or source_branch == target_branch):
            raise PairError("pair_ref_mismatch", side=side)
        if not all(_valid_sha(row.get(key)) for key in ("head_sha", "target_sha")):
            raise PairError("pair_evidence_unavailable", 3, side=side)
        if row.get("state") == "open" and row.get("source_sha") != row["head_sha"]:
            raise PairError("pair_head_drift", side=side)
        if row.get("state") == "merged" and not _valid_sha(row.get("merge_sha")):
            raise PairError("pair_merge_sha_unavailable", 3, side=side)
        if (type(row.get("draft")) is not bool or any(not isinstance(row.get(key), str)
                or not _DIGEST.fullmatch(row[key]) for key in _FIELDS[:2])):
            raise PairError("pair_metadata_unavailable", 3, side=side)
    return snapshot


def assess(snapshot, git, direction):
    """Plan one fast-forward; patch equivalence can never authorize a rewrite."""
    if direction not in DIRECTIONS:
        raise PairError("pair_direction_required", 2)
    src, dst = DIRECTIONS[direction]
    left, right = snapshot[src], snapshot[dst]
    old, new = right["head_sha"], left["head_sha"]
    try:
        relation, history = history_assessment(git, left, right)
    except (PairError, TGitError) as error:
        # Preserve the reviewed provider snapshots even when local history
        # cannot be proved. Do not fetch implicitly or classify it as divergence.
        relation = "unavailable"
        history = {"patch_equivalence": "unavailable", "reason_code": error.code}
    fields = [key for key in _FIELDS if left[key] != right[key]]
    metadata = {"status": "blocked" if fields else "matched",
                "reason_code": "pair_metadata_write_unproven" if fields else None,
                "fields": [{"field": key, "expected_destination": right[key],
                            "desired_source": left[key]} for key in fields]}
    blockers = []
    if left["state"] != "open" or right["state"] != "open":
        blockers.append("pair_not_open")
    if left["target_sha"] != right["target_sha"]:
        blockers.append("pair_base_conflict")
    if relation == "unavailable":
        blockers.append("pair_history_unavailable")
    else:
        if not history["source_base_ancestor"] or not history["destination_base_ancestor"]:
            blockers.append("pair_base_not_ancestor")
        if relation not in ("equal", "fast-forward"):
            blockers.append("pair_history_conflict")
    if fields:
        blockers.append("pair_metadata_conflict")
    return {"direction": direction, "source": src, "destination": dst, "expected_old_sha": old,
            "desired_sha": new, "relation": relation, "history_evidence": history,
            "changed_fields": fields, "metadata_plan": metadata, "blockers": blockers}


def prove_merged(snapshot, git):
    """Different squash SHAs are permitted only with real local tree proof."""
    if any(row["state"] != "merged" for row in snapshot.values()):
        return {"verified": False, "reason": "provider_merge_incomplete"}
    if snapshot["github"]["head_sha"] != snapshot["gitlab"]["head_sha"]:
        return {"verified": False, "reason": "original_head_conflict"}
    evidence = {}
    for side, row in snapshot.items():
        if not git.ancestor(row["merge_sha"], row["target_sha"]):
            return {"verified": False, "reason": "merged_commit_not_on_target", "side": side}
        evidence[side] = {"merge_sha": row["merge_sha"], "merge_tree": git.tree(row["merge_sha"]),
                          "target_sha": row["target_sha"], "target_tree": git.tree(row["target_sha"])}
    left, right = evidence["github"], evidence["gitlab"]
    verified = left["merge_tree"] == right["merge_tree"] and left["target_tree"] == right["target_tree"]
    return {"verified": verified, "reason": "merged_trees_equal" if verified else "merged_tree_conflict",
            "evidence": evidence}


def child_operation_id(op_id):
    return "pair-" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]


def github_push_args(remote, branch, old, new):
    """One exact lease, no implicit refspecs, tags, or submodule pushes."""
    if (not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", remote)
            or not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch)
            or not _valid_sha(old) or not _valid_sha(new)):
        raise PairError("pair_push_arguments_invalid", 2)
    ref = f"refs/heads/{branch}"
    return ["-c", f"remote.{remote}.mirror=false", "-c", "push.pushOption=",
            "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{old}", remote, f"{new}:{ref}"]


def _after_sync(before, after, plan):
    src, dst = plan["source"], plan["destination"]
    if before[src] != after[src]:
        return False
    expected = {**before[dst], "head_sha": plan["desired_sha"], "source_sha": plan["desired_sha"]}
    return after[dst] == expected


def sync(*, binding, op_id, plan_sha256, plan_only, observe, git, publish, store):
    """One read-only plan or one authorized source update, no unknown replay.

    Direct publishers mark the attempt immediately before mutation. The
    subprocess publisher reserves delegation first, then reports its child
    journal's dispatch evidence. A lost response keeps the reservation;
    only a proven not-started refusal permits another attempt.
    """
    def read():
        return check_pair(observe(), source_branch=binding["source_branch"],
                          target_branch=binding["target_branch"])

    def make_plan(snapshot):
        action = assess(snapshot, git, binding["direction"])
        return {"binding": binding, "snapshot": snapshot, "action": action}

    if plan_only:
        plan = make_plan(read())
        blocked = bool(plan["action"]["blockers"])
        unavailable = plan["action"]["relation"] == "unavailable"
        return {"ok": not blocked, "exit_code": 3 if unavailable else 4 if blocked else 0,
                "outcome": "blocked" if unavailable else "conflict" if blocked else "planned",
                "planned": True,
                "plan_sha256": digest(plan), "snapshot": plan["snapshot"], "action": plan["action"],
                "mutation_attempted": False}
    if (not isinstance(plan_sha256, str) or not _DIGEST.fullmatch(plan_sha256)
            or binding.get("authorize") != ["sync-source"]):
        raise PairError("pair_sync_authorization_required", 2)
    request = digest({"binding": binding, "plan_sha256": plan_sha256})
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        if record and (record.get("command") != "sync-pair" or record.get("request_digest") != request):
            raise PairError("operation_request_conflict")
        if record and record.get("status") == "completed":
            return {**record["result"], "cached": True}
        attempted = bool((record or {}).get("attempted"))
        pending = bool((record or {}).get("dispatch_pending"))
        if record:
            plan = record["plan"]
            if digest(plan) != plan_sha256:
                raise PairError("saved_plan_conflict")
        else:
            plan = make_plan(read())
            if digest(plan) != plan_sha256:
                raise PairError("pair_plan_stale", observed_plan_sha256=digest(plan),
                                observed=plan["snapshot"])
        action = plan["action"]
        if action["blockers"]:
            unavailable = action["relation"] == "unavailable"
            return {"ok": False, "exit_code": 3 if unavailable else 4,
                    "outcome": "blocked" if unavailable else "conflict", "action": action,
                    "snapshot": plan["snapshot"], "plan_sha256": plan_sha256,
                    "mutation_attempted": False}
        if not record:
            store.upsert_operation(op_id, {"command": "sync-pair", "request_digest": request,
                                           "plan": plan, "status": "planned", "attempted": False})
        before = plan["snapshot"]
        child = (record or {}).get("child")
        if not attempted and not pending:
            fresh = read()
            if fresh != before:
                raise PairError("pair_plan_stale", observed=fresh)
            if action["relation"] == "fast-forward":
                child_id = child_operation_id(op_id)
                def mark_attempted(state="attempted"):
                    nonlocal attempted, pending, child
                    if attempted or state == "delegated" and pending:
                        raise PairError("pair_duplicate_dispatch")
                    if state == "not_started":
                        if not pending:
                            raise PairError("pair_dispatch_evidence_invalid")
                        store.upsert_operation(op_id, {"dispatch_pending": False, "child": None,
                                                       "status": "planned"})
                        pending, child = False, None
                        return
                    if state not in ("delegated", "attempted"):
                        raise PairError("pair_dispatch_evidence_invalid")
                    child = {"outcome": "unknown", "child_op_id": child_id}
                    # Reserve before launching the driver, but do not claim a
                    # mutation attempt until its actual boundary is proven.
                    new_attempted, new_pending = state == "attempted", state == "delegated"
                    store.upsert_operation(op_id, {"attempted": new_attempted, "dispatch_pending": new_pending,
                                                   "status": "in_progress", "child": child})
                    attempted, pending = new_attempted, new_pending

                try:
                    published = publish(action, before, op_id, mark_attempted)
                    if not attempted and not pending:
                        raise PairError("pair_dispatch_not_started", 3)
                    child = {**child, **published}
                except Exception as error:
                    if not attempted and not pending:
                        # No dispatch occurred. Keep the pinned plan retryable
                        # and preserve the typed preflight refusal, not unknown.
                        result = {"ok": False, "exit_code": getattr(error, "exit_code", 3),
                                  "outcome": "blocked", "mutation_attempted": False,
                                  "error": {"code": getattr(error, "code", "pair_preflight_failed"),
                                            "details": error.details if isinstance(error, PairError) else {}},
                                  "action": action, "snapshot": fresh, "plan_sha256": plan_sha256,
                                  "child": None, "cached": False}
                        store.upsert_operation(op_id, {"status": "blocked", "result": result})
                        return result
                    # A lost delegated result or a confirmed attempt might
                    # have changed the remote. Neither permits another push.
                store.upsert_operation(op_id, {"child": child})
        try:
            after = read()
            verified = _after_sync(before, after, action)
        except Exception:
            after, verified = None, False
        possibly_dispatched = attempted or pending
        result = {"ok": verified, "exit_code": 0 if verified else 3 if possibly_dispatched else 4,
                  "outcome": "synced" if verified else "unknown" if possibly_dispatched else "conflict",
                  "mutation_attempted": possibly_dispatched, "dispatch_pending": pending,
                  "action": action, "snapshot": after, "plan_sha256": plan_sha256,
                  "planned_snapshot": before, "child": child, "cached": False,
                  "proof": "provider_readback" if verified else None}
        store.upsert_operation(op_id, {"status": "completed" if verified else "unknown" if possibly_dispatched else "blocked",
                                       "result": result})
        return result


class GitEvidence:
    """Use the existing isolated, read-only local Git runner for commit evidence."""

    def __init__(self, git):
        self.git = git

    def _commit(self, sha):
        if not _valid_sha(sha) or self.git.text("cat-file", "-t", sha) != "commit":
            raise PairError("pair_commit_unavailable", 3, sha=sha)

    def ancestor(self, old, new):
        self._commit(old)
        self._commit(new)
        if self.git.text("rev-parse", "--is-shallow-repository") != "false":
            raise PairError("pair_shallow_history", 3)
        return self.git.run("merge-base", "--is-ancestor", old, new, allowed=(0, 1))[0] == 0

    def tree(self, sha):
        self._commit(sha)
        tree = self.git.text("rev-parse", f"{sha}^{{tree}}")
        if not _valid_sha(tree) or self.git.text("cat-file", "-t", tree) != "tree":
            raise PairError("pair_tree_unavailable", 3, sha=sha)
        return tree


def merge_assessment(snapshot, git, approval=None):
    """Never mistake provider state or a matching head for a completed merge."""
    states = {side: row["state"] for side, row in snapshot.items()}
    if all(value == "merged" for value in states.values()):
        return prove_merged(snapshot, git)
    if states != {"github": "merged", "gitlab": "open"}:
        return {"verified": False, "reason": "cross_provider_merge_not_implemented", "restore_source": False}
    gh, gl = snapshot["github"], snapshot["gitlab"]
    if gh["head_sha"] != gl["head_sha"]:
        return {"verified": False, "reason": "original_head_conflict", "restore_source": False}
    if not git.ancestor(gh["merge_sha"], gh["target_sha"]):
        return {"verified": False, "reason": "github_merge_unproven", "restore_source": False}
    # Only explicit unsatisfied required rules/counts justify restoring a
    # source ref. Missing or malformed approval evidence is not a denial.
    if not isinstance(approval, dict) or approval.get("observed_sha") != gl["head_sha"]:
        return {"verified": False, "reason": "approval_evidence_unavailable", "restore_source": False}
    blockers = approval.get("blockers")
    if not isinstance(blockers, list) or any(not isinstance(item, dict) for item in blockers):
        return {"verified": False, "reason": "approval_evidence_unavailable", "restore_source": False}
    codes = {item.get("code") for item in blockers}
    if codes & {"approval_evidence_incomplete", "required_approval_rules_unavailable", "head_drift", "not_open"}:
        return {"verified": False, "reason": "approval_evidence_unavailable", "restore_source": False}
    missing = any((item.get("code") == "approvals_outstanding" and type(item.get("detail")) is int
                   and item["detail"] > 0) or (item.get("code") == "approval_rule_unsatisfied"
                   and type(item.get("required")) is int and item["required"] > 0) for item in blockers)
    return {"verified": False, "reason": "required_approval_missing" if missing else "cross_provider_merge_not_implemented",
            "restore_source": missing, "original_head_sha": gh["head_sha"],
            "blocker_codes": sorted(str(code) for code in codes if isinstance(code, str))}
