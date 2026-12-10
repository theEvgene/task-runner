"""One explicit base synchronization: pinned plan, per-target CAS, readback only on uncertainty."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone


SCHEMA = "t-git-sync-base/1"


class SyncError(ValueError):
    def __init__(self, code, exit_code=4, **details):
        super().__init__(code)
        self.code, self.exit_code, self.details = code, exit_code, details


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def assessment(adapter, source, snapshot):
    actions = []
    for key in adapter.targets:
        row = snapshot["targets"][key]
        old, new = row["sha"], source.tip
        blocker = None
        if old != new:
            if row.get("blocker"):
                blocker = row["blocker"]
            elif not adapter.ancestor(source, old):
                blocker = "not-fast-forward"
        actions.append({"target": key, "expected_old_sha": old, "desired_sha": new,
                        "relation": "equal" if old == new else "blocked" if blocker else "fast-forward",
                        "blocker": blocker})
    return actions


def sync(*, adapter, source, store, op_id, plan_only, plan_sha256=None):
    """The source is an already verified fresh signed remote export, never a Lenovo local ref.

    Source reads/imports into private scratch space are nonpublication work.
    An attempted target is permanently readback-only. A later target may be
    written only when all preceding targets have matching independent readback.
    """
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        if record and (record.get("command") != "sync-base" or record.get("binding") != adapter.binding):
            raise SyncError("operation-request-conflict")
        if plan_only:
            if record and record.get("plan"):
                raise SyncError("operation-already-planned", 2, plan_sha256=record.get("plan_sha256"))
            source.assert_fresh()
            snapshot = adapter.observe()
            actions = assessment(adapter, source, snapshot)
            plan = {"binding": adapter.binding, "source": source.evidence, "snapshot": snapshot,
                    "actions": actions, "created_at": now()}
            pin = digest(plan)
            blocked = any(row["blocker"] for row in actions)
            result = {"ok": not blocked, "exit_code": 4 if blocked else 0,
                      "outcome": "blocked" if blocked else "planned", "planned": True,
                      "plan_sha256": pin, "plan": plan, "write_attempts": 0}
            store.upsert_operation(op_id, {"command": "sync-base", "binding": adapter.binding,
                                           "plan": plan, "plan_sha256": pin, "status": "planned",
                                           "steps": {}, "result": result})
            return result
        if not record or not record.get("plan") or record.get("plan_sha256") != plan_sha256:
            raise SyncError("reviewed-plan-required", 2)
        plan = record["plan"]
        if digest(plan) != plan_sha256:
            raise SyncError("saved-plan-conflict")
        if record.get("status") == "completed":
            return {**record["result"], "cached": True}
        if any(row["blocker"] for row in plan["actions"]):
            raise SyncError("plan-blocked")
        steps = dict(record.get("steps") or {})
        desired = plan["source"]["sha"]
        # A distinct export made after this plan is mandatory on apply/resume.
        source.assert_fresh(after=plan["created_at"], exclude_job=plan["source"]["job_id"])
        attempts = lambda: sum(row.get("attempted") is True for row in steps.values())

        def finish(outcome, code, reason, snapshot=None):
            result = {"ok": code == 0, "exit_code": code, "outcome": outcome,
                      "reason": reason, "plan_sha256": plan_sha256, "source": source.evidence,
                      "snapshot": snapshot, "steps": steps, "write_attempts": attempts(),
                      "verified_updates": sum(row.get("attempted") is True and row.get("verified") is True
                                              for row in steps.values()), "cached": False}
            store.upsert_operation(op_id, {"status": "completed" if code == 0 else outcome,
                                           "steps": steps, "result": result})
            return result

        def stop(reason, snapshot=None, unknown=False):
            return finish("unknown" if unknown else "partial" if attempts() else "blocked",
                          3 if unknown else 4, reason, snapshot)

        def check_targets(snapshot):
            # A prior attempted-but-not-yet-verified target may be at either
            # the old or the desired SHA. No other unexpected change is allowed.
            for action in plan["actions"]:
                key = action["target"]
                step = steps.get(key, {})
                row = snapshot["targets"][key]
                if row.get("common_dir") != plan["snapshot"]["targets"][key].get("common_dir"):
                    return "local-repo-identity-changed"
                old = action["expected_old_sha"]
                allowed = {desired} if step.get("verified") else {old, desired} if step.get("attempted") else {old}
                if row["sha"] not in allowed:
                    return "target-drift"
                if row["sha"] != desired and row.get("blocker"):
                    return row["blocker"]
            # GitHub is observed even if not selected; it is not implicitly written.
            if "github" not in adapter.targets and snapshot["github_sha"] != plan["snapshot"]["github_sha"]:
                return "unselected-github-drift"
            return None

        # Adopt completed writes by readback before deciding whether another
        # write is permissible, including when the remote source has drifted.
        try:
            snapshot = adapter.observe()
        except Exception:
            return stop("readback-unavailable", unknown=bool(attempts()))
        for action in plan["actions"]:
            key = action["target"]
            step = steps.get(key, {})
            if step.get("attempted") and not step.get("verified"):
                observed = snapshot["targets"][key]["sha"]
                if (observed == desired and snapshot["targets"][key].get("common_dir")
                        == plan["snapshot"]["targets"][key].get("common_dir")):
                    steps[key] = {**step, "verified": True, "observed_sha": observed}
                    store.upsert_operation(op_id, {"steps": steps})
                else:
                    return stop("attempted-target-unresolved", snapshot, unknown=True)
        if source.tip != desired:
            return stop("source-drift", snapshot)
        for action in plan["actions"]:
            key, old = action["target"], action["expected_old_sha"]
            if steps.get(key, {}).get("verified"):
                continue
            try:
                source.assert_fresh()
                snapshot = adapter.observe()
                blocker = check_targets(snapshot)
                if blocker:
                    return stop(blocker, snapshot)
                if old == desired:
                    steps[key] = {"attempted": False, "verified": True, "observed_sha": desired}
                    store.upsert_operation(op_id, {"steps": steps})
                    continue
                if not adapter.ancestor(source, old):
                    return stop("not-fast-forward", snapshot)
                # Fetch into a private staging ref, never a selected branch.
                adapter.stage(source, key, op_id)
                source.assert_fresh()
                snapshot = adapter.observe()
                blocker = check_targets(snapshot)
                if blocker:
                    return stop(blocker, snapshot)
                steps[key] = {"attempted": True, "verified": False, "expected_old_sha": old}
                store.upsert_operation(op_id, {"steps": steps, "status": "in_progress"})
                try:
                    adapter.write(source, key, old, op_id)
                except Exception:
                    pass  # The attempt is durable; only independent readback may settle it.
                snapshot = adapter.observe()
                observed = snapshot["targets"][key]["sha"]
                if (observed != desired or snapshot["targets"][key].get("common_dir")
                        != plan["snapshot"]["targets"][key].get("common_dir")):
                    return stop("attempted-target-unresolved", snapshot, unknown=True)
                steps[key] = {**steps[key], "verified": True, "observed_sha": observed}
                store.upsert_operation(op_id, {"steps": steps})
            except Exception as error:
                return stop(getattr(error, "code", "operation-unavailable"),
                            unknown=bool(steps.get(key, {}).get("attempted") and not steps[key].get("verified")))
        try:
            snapshot = adapter.observe()
        except Exception:
            return stop("final-readback-unavailable", unknown=bool(attempts()))
        if check_targets(snapshot) or any(snapshot["targets"][key]["sha"] != desired for key in adapter.targets):
            return stop("final-readback-conflict", snapshot)
        return finish("synced" if attempts() else "no-op", 0, "verified-readback", snapshot)
