"""One journaled publication pass over the ordered stack layers.

The entry module owns intent, planning and resume. This module performs the
single pass that observes both providers, proves each exact lease, dispatches
one child per layer and provider, and classifies the readback. It never repeats
a child that already left for a provider.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .errors import EXIT_BLOCKED, EXIT_CONFLICT, EXIT_OK, EXIT_UNKNOWN, TGitError
from .pair_contract import PairError
from .stack_git import Git

RESULT_SCHEMA = "t-git-stack-publish/1"
SIDES = ("github", "gitlab")
# A proven pre-submit refusal releases only its own reservation, so the same
# operation may continue.  Retrying is bounded: after this many proven refusals
# for one child the operation stops with the recorded typed reason instead of
# dispatching again.
REFUSAL_LIMIT = 2


def _provider_row(snapshot: dict[str, Any], side: str) -> dict[str, Any]:
    row = snapshot.get(side) if isinstance(snapshot, dict) else None
    if not isinstance(row, dict):
        raise PairError("stack_provider_evidence_unavailable", 3, side=side)
    return row


def _child_id(op_id: str, ref: str, side: str) -> str:
    raw = f"{op_id}\0{ref}\0{side}".encode("utf-8")
    return "stack-" + hashlib.sha256(raw).hexdigest()[:32]


def _layers(plan: dict[str, Any], op_id: str) -> list[dict[str, Any]]:
    rows = []
    for step in plan["steps"]:
        rows.append({"ref": step["ref"], "parent_ref": step["parent_ref"],
                     "providers": {side: {
                         "child_id": _child_id(op_id, step["ref"], side),
                         "expected_old_sha": step["providers"][side]["expected_old_sha"],
                         "desired_sha": step["new_sha"],
                         "expected_target_sha": step["expected_target_sha"],
                         "status": "pending", "attempts": 0, "refused": 0,
                         "observed_sha": None, "reason": None} for side in SIDES}})
    return rows


def _prove_step(manifest: dict[str, Any], step: dict[str, Any]) -> None:
    """Prove the exact new parent and tip tree with real artifact objects."""
    update = next((item for item in manifest["updates"] if item["ref"] == step["ref"]), None)
    if update is None:
        raise PairError("stack_artifact_selection_mismatch", ref=step["ref"])
    if (update["new_sha"] != step["new_sha"]
            or update["new_base_sha"] != step["expected_target_sha"]
            or update["tree_after"] != step["tree_after"]
            or update["tree_before"] != step["tree_before"]):
        raise PairError("stack_artifact_parent_mismatch", ref=step["ref"])
    git = Git(Path(manifest["repo"]))
    chain = git.linear(step["expected_target_sha"], step["new_sha"])
    if not chain or git.commit(step["new_sha"])["tree"] != step["tree_after"]:
        raise PairError("stack_artifact_tree_mismatch", ref=step["ref"])


def _classify(published: dict[str, Any], observed: str, old: str, new: str) -> str:
    if observed == new:
        return "applied"
    if observed != old:
        return "unknown"
    if published.get("outcome") == "refused":
        return "refused"
    # A sent/unknown mutation that left the old ref is not proof of no effect.
    return "unknown"


def _result(status: str, code: int, plan: dict[str, Any], layers: list[dict[str, Any]],
            **extra: Any) -> dict[str, Any]:
    return {"schema": RESULT_SCHEMA, "ok": status == "published", "exit_code": code,
            "outcome": status, "publication_ready": True, "published": status == "published",
            "publication_plan_sha256": plan["publication_plan_sha256"],
            "artifact_sha256": plan["artifact_sha256"], "layers": layers, **extra}


def _persist(store: Any, op_id: str, layers: list[dict[str, Any]], **fields: Any) -> None:
    store.upsert_operation(op_id, {**fields, "layers": layers})


def run_publication(intent: dict[str, Any], manifest: dict[str, Any], plan: dict[str, Any],
                    owner: Any, store: Any, op_id: str, layers: list[dict[str, Any]],
                    request: str) -> dict[str, Any]:
    for index, step in enumerate(plan["steps"]):
        layer = layers[index] if index < len(layers) else None
        if not isinstance(layer, dict) or layer.get("ref") != step["ref"]:
            raise TGitError("stack_publish_journal_mismatch",
                            "Saved layer order differs from the plan.",
                            exit_code=EXIT_CONFLICT)
        snapshot = owner.observe(step["ref"])
        for position, side in enumerate(SIDES):
            if position:
                # The first provider write invalidates the earlier snapshot;
                # read both providers again before the second exact lease.
                snapshot = owner.observe(step["ref"])
            child = (layer.get("providers") or {}).get(side)
            if not isinstance(child, dict) or not isinstance(child.get("child_id"), str):
                raise TGitError("stack_publish_journal_mismatch",
                                "The saved layer journal is incomplete.",
                                exit_code=EXIT_CONFLICT)
            row = _provider_row(snapshot, side)
            if row.get("state") != "open":
                return _blocked(plan, layers, "stack_publish_provider_not_open",
                                EXIT_CONFLICT, ref=step["ref"], side=side)
            if child["status"] == "refused":
                return _blocked(plan, layers, child.get("reason") or "stack_publish_refused",
                                EXIT_BLOCKED, ref=step["ref"], side=side)
            if child["status"] == "applied":
                if row.get("source_sha") != child["desired_sha"]:
                    return _blocked(plan, layers, "stack_publish_drift",
                                    EXIT_CONFLICT, ref=step["ref"], side=side,
                                    expected_sha=child["desired_sha"],
                                    observed_sha=row.get("source_sha"))
                continue
            if child["status"] in ("attempted", "unknown"):
                observed = row.get("source_sha")
                if observed == child["desired_sha"]:
                    child.update(status="applied", observed_sha=observed)
                    _persist(store, op_id, layers, status="in_progress")
                    continue
                return _blocked(plan, layers, "stack_publish_unknown", EXIT_UNKNOWN,
                                ref=step["ref"], side=side,
                                child_id=child["child_id"], observed_sha=observed)
            if row.get("source_sha") != child["expected_old_sha"]:
                return _blocked(plan, layers, "stack_publish_stale_child",
                                EXIT_CONFLICT, ref=step["ref"], side=side,
                                expected_sha=child["expected_old_sha"],
                                observed_sha=row.get("source_sha"))
            if row.get("target_sha") != child["expected_target_sha"]:
                return _blocked(plan, layers, "stack_publish_stale_target",
                                EXIT_CONFLICT, ref=step["ref"], side=side,
                                expected_sha=child["expected_target_sha"],
                                observed_sha=row.get("target_sha"))
            if not step["changed"]:
                child.update(status="applied", observed_sha=row.get("source_sha"))
                _persist(store, op_id, layers, status="in_progress")
                continue
            if child["attempts"]:
                return _blocked(plan, layers, "stack_publish_unknown", EXIT_UNKNOWN,
                                ref=step["ref"], side=side, child_id=child["child_id"])
            if child.get("refused", 0) >= REFUSAL_LIMIT:
                return _blocked(plan, layers, "stack_publish_refused_repeated", EXIT_BLOCKED,
                                ref=step["ref"], side=side, reason=child.get("reason"),
                                refusals=child.get("refused"))
            try:
                _prove_step(manifest, step)
            except PairError as error:
                return _blocked(plan, layers, error.code, EXIT_CONFLICT,
                                ref=step["ref"], side=side)
            attempts = {"count": 0}

            def mark_attempted(mode: str = "sent") -> None:
                if mode == "not_started":
                    # A definitive pre-dispatch refusal released nothing at the
                    # provider: drop only this child's own reservation so the
                    # same operation can continue, and keep the refusal count.
                    if child.get("status") == "attempted":
                        child.update(status="pending", attempts=0,
                                     observed_sha=row.get("source_sha"))
                    child.update(refused=child.get("refused", 0) + 1)
                    _persist(store, op_id, layers, status="in_progress")
                    return
                attempts["count"] += 1
                child.update(status="attempted", attempts=child["attempts"] + 1,
                             observed_sha=row.get("source_sha"))
                _persist(store, op_id, layers, status="in_progress", attempted=True)

            try:
                published = owner.publish(step["ref"], side, step, snapshot,
                                          child["child_id"], mark_attempted, intent,
                                          plan["publication_plan_sha256"])
            except PairError as error:
                if not child["attempts"]:
                    child.update(reason=error.code)
                    _persist(store, op_id, layers, status="in_progress")
                    return _blocked(plan, layers, error.code, error.exit_code,
                                    ref=step["ref"], side=side)
                published = {"outcome": "unknown", "reason": error.code}
            except TGitError as error:
                if not child["attempts"]:
                    raise
                # The driver already ran behind this reservation: a mutation may
                # have been sent, so the only safe classification is unknown.
                published = {"outcome": "unknown", "reason": error.code}
            try:
                after = owner.observe(step["ref"])
                observed = _provider_row(after, side).get("source_sha")
            except PairError as error:
                _persist(store, op_id, layers, status="in_progress")
                return _blocked(plan, layers, "stack_publish_readback_unavailable",
                                EXIT_UNKNOWN, ref=step["ref"], side=side,
                                child_id=child["child_id"], detail=error.code)
            status = _classify(published, observed, child["expected_old_sha"],
                               child["desired_sha"])
            child.update(status=status, observed_sha=observed,
                         reason=published.get("reason"))
            _persist(store, op_id, layers, status="in_progress")
            if status == "refused":
                return _blocked(plan, layers, published.get("reason") or "stack_publish_refused",
                                EXIT_BLOCKED, ref=step["ref"], side=side)
            if status == "unknown":
                return _blocked(plan, layers, "stack_publish_unknown", EXIT_UNKNOWN,
                                ref=step["ref"], side=side,
                                child_id=child["child_id"], observed_sha=observed)
        final = owner.observe(step["ref"])
        for side in SIDES:
            row = _provider_row(final, side)
            expected = layer["providers"][side]
            if (row.get("source_sha") != step["new_sha"]
                    or row.get("target_sha") != step["expected_target_sha"]):
                return _blocked(plan, layers, "stack_publish_readback_mismatch",
                                EXIT_CONFLICT, ref=step["ref"], side=side,
                                expected_sha=step["new_sha"],
                                observed_sha=row.get("source_sha"),
                                expected_target=step["expected_target_sha"],
                                observed_target=row.get("target_sha"))
    _persist(store, op_id, layers, status="published")
    return _result("published", EXIT_OK, plan, layers,
                   next_actions=[{"kind": "readback", "command": "t-git stack-publish",
                                  "reason": "Both providers are at the planned heads"}],
                   mutation_sequence=_sequence(layers))


def _sequence(layers: list[dict[str, Any]]) -> list[str]:
    rows = []
    for layer in layers:
        for side in SIDES:
            if layer["providers"][side]["attempts"]:
                rows.append(f"{layer['ref']}:{side}")
    return rows


def _blocked(plan: dict[str, Any], layers: list[dict[str, Any]], code: str,
             exit_code: int, **details: Any) -> dict[str, Any]:
    return _result("unknown" if exit_code == EXIT_UNKNOWN else
                   "conflict" if exit_code == EXIT_CONFLICT else "blocked",
                   exit_code, plan, layers, error={"code": code, "details": details},
                   next_actions=[{"kind": "resume" if exit_code == EXIT_UNKNOWN else "input",
                                  "command": "t-git stack-publish",
                                  "reason": "Read back the same operation and providers; "
                                            "never repeat an unknown or refused child"}],
                   mutation_sequence=_sequence(layers))
