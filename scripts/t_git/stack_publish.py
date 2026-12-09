"""Explicit, durable publication of a verified stack rewrite artifact.

The local DAG, the prepared artifact and the paired provider identities are
already read-only inputs.  This module adds the separate publication intent:
an explicit ``publish-rewrite`` authorization and reviewed plan digest bound
to exact per-provider leases, plus a journal that records every layer/provider
child ID before dispatch.  It adds no transport: the paired adapters reuse the
existing private GitHub push and the signed Lenovo delivery owner.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import retain_source, stack
from .errors import (EXIT_BLOCKED, EXIT_CONFLICT, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN,
                     TGitError)
from .pair_contract import PairError, digest
from .stack_pair_plan import bind_stack, bind_stack_resume, publication_plan
from .stack_prepare import verify_artifact
from .stack_publish_run import RESULT_SCHEMA, SIDES, _layers, run_publication
from t_gitlab.models import TGitlabError
from t_gitlab.pair_state import EvidenceError

CONFIG_SCHEMA = "t-git-stack-publish/1"
PLAN_SCHEMA = "t-git-stack-publish-plan/1"
AUTHORIZATION = ["publish-rewrite"]
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _fail(code: str, message: str, *, exit_code: int = EXIT_INVALID, **details: Any) -> None:
    raise TGitError(code, message, exit_code=exit_code, details=details)


def load_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate the explicit publication intent before any provider read."""
    required = {"schema", "artifact_dir", "artifact_sha256", "pair_config_file"}
    optional = {"authorize", "state_dir"}
    if (not isinstance(config, dict) or config.get("schema") != CONFIG_SCHEMA
            or not required <= set(config) or set(config) - required - optional):
        _fail("stack_publish_config_invalid", "Use t-git-stack-publish/1 with artifact and pair inputs.")
    for key in ("artifact_dir", "pair_config_file"):
        value = config.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            _fail("stack_publish_config_invalid", f"{key} must be an absolute path.")
    if not isinstance(config.get("artifact_sha256"), str) or not _DIGEST.fullmatch(
            config["artifact_sha256"]):
        _fail("stack_publish_config_invalid", "artifact_sha256 must be 64 lowercase hex.")
    authorize = config.get("authorize", [])
    if authorize not in ([], AUTHORIZATION):
        _fail("stack_publish_authorization_invalid",
              "authorize must be [] for a plan or exactly ['publish-rewrite'] for apply.")
    state_dir = config.get("state_dir")
    if state_dir is not None and (not isinstance(state_dir, str) or not Path(state_dir).is_absolute()):
        _fail("stack_publish_config_invalid", "state_dir must be absolute when supplied.")
    normalized = dict(config)
    normalized["authorize"] = list(authorize)
    return normalized


def _stack_config(manifest: dict[str, Any]) -> dict[str, Any]:
    return {"schema": "t-git-stack-config/1", "repo": manifest["source_repo"],
            "base": manifest["base"], "branches": manifest["source_branches"]}


def _readiness(plan: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons = []
    if not plan.get("steps"):
        reasons.append("stack_publication_no_selected_steps")
    for step in plan.get("steps", []):
        if step.get("changed") and not step.get("new_sha"):
            reasons.append("stack_publication_new_head_missing")
        for side in SIDES:
            row = (step.get("providers") or {}).get(side)
            if not isinstance(row, dict) or not row.get("expected_old_sha"):
                reasons.append(f"stack_publication_{side}_lease_missing")
    return (not reasons, reasons)


def _inspect_verified(manifest: dict[str, Any]) -> dict[str, Any]:
    info = stack.inspect(_stack_config(manifest))
    if not info["worktree_clean"]:
        _fail("stack-dirty-worktree", "Publication requires a clean source worktree.",
              exit_code=EXIT_CONFLICT)
    if info["stale_refs"] or info["needs_rebase_refs"]:
        _fail("stack_publication_stale_plan", "Live stack pins changed after preparation.",
              exit_code=EXIT_CONFLICT,
              stale_refs=info["stale_refs"], needs_rebase_refs=info["needs_rebase_refs"])
    return info


def build_plan(intent: dict[str, Any], manifest: dict[str, Any],
               linked: dict[str, Any]) -> dict[str, Any]:
    """Plan from verified artifact plus live linked pair evidence only."""
    info = _inspect_verified(manifest)
    base = publication_plan(info, manifest, linked, intent["artifact_sha256"])
    ready, reasons = _readiness(base)
    body = {key: base[key] for key in
            ("pair_evidence_sha256", "artifact_sha256", "steps", "unselected_descendants")}
    plan = {**body, "publication_plan_sha256": digest(body),
            "publication_ready": ready, "reason_code": None if ready else reasons[0],
            "requires": ([] if ready else ["fresh per-provider leases",
                                           "verified rewritten-history Lenovo owner",
                                           "durable per-layer same-op publication and readback"]),
            "read_only": True, "published": False}
    return {"schema": PLAN_SCHEMA, "ok": ready, "plan": plan,
            "artifact_sha256": intent["artifact_sha256"],
            "publication_ready": ready, "reason_code": None if ready else reasons[0]}


class OwnedStackPublisher:
    """Bind each stack layer to its existing paired provider adapter."""

    def __init__(self, manifest: dict[str, Any], pair_config_file: str, runner,
                 resume: tuple[dict[str, Any], list[dict[str, Any]]] | None = None):
        self.runner = runner
        self.manifest = manifest
        self.adapters: dict[str, Any] = {}
        info = stack.inspect(_stack_config(manifest))
        pairs = retain_source.load_config(pair_config_file)
        if resume is None:
            self.linked = bind_stack(info, pairs, self._factory)
        else:
            # A partial success legitimately moved a provider head, so re-assert
            # only the identity/route/mapping proofs and validate the persisted
            # plan and journal against exact live head/target guards.
            self.linked = bind_stack_resume(info, pairs, self._factory, *resume)
        self.info = info

    def _factory(self, path):
        from .pair_adapter import PairAdapter

        adapter = PairAdapter(path, "stack-publish", self.runner)
        self.adapters[adapter.binding["source_branch"]] = adapter
        return adapter

    def observe(self, ref: str) -> dict[str, Any]:
        adapter = self.adapters[ref.removeprefix("refs/heads/")]
        return adapter.observe()

    def publish(self, ref: str, side: str, step: dict[str, Any], snapshot: dict[str, Any],
                child_id: str, mark_attempted, intent: dict[str, Any],
                plan_sha256: str) -> dict[str, Any]:
        adapter = self.adapters[ref.removeprefix("refs/heads/")]
        action = {"destination": side,
                  "expected_old_sha": step["providers"][side]["expected_old_sha"],
                  "desired_sha": step["new_sha"],
                  "expected_target_sha": step["expected_target_sha"],
                  "tree_sha": step["tree_after"],
                  "worktree": self.manifest["repo"],
                  "artifact_sha256": intent["artifact_sha256"],
                  "publication_plan_sha256": plan_sha256,
                  "rewrite_proved": True}
        return adapter.publish_rewrite(action, snapshot, child_id, mark_attempted)



def execute_plan(intent: dict[str, Any], manifest: dict[str, Any], plan: dict[str, Any],
                 owner: Any, store: Any, op_id: str) -> dict[str, Any]:
    """One journaled publication attempt; never repeats an unknown child."""
    plan_sha256 = plan["publication_plan_sha256"]
    request = digest({"artifact_sha256": intent["artifact_sha256"],
                      "publication_plan_sha256": plan_sha256,
                      "authorize": intent["authorize"]})
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        if record and (record.get("command") != "stack-publish"
                       or record.get("request_digest") != request):
            _fail("stack_publish_request_conflict",
                  "The same operation ID names a different publication intent.",
                  exit_code=EXIT_CONFLICT)
        if record and record.get("status") == "published":
            return {**record["result"], "cached": True}
        if record is None:
            layers = _layers(plan, op_id)
            store.upsert_operation(op_id, {
                "command": "stack-publish", "request_digest": request,
                "plan": plan, "layers": layers, "status": "planned", "attempted": False})
        else:
            layers = record["layers"]
        result = run_publication(intent, manifest, plan, owner, store, op_id,
                             layers, request)
        store.upsert_operation(op_id, {"status": result["outcome"], "result": result,
                                       "layers": layers})
        return result



def _manifest_for(intent: dict[str, Any]) -> dict[str, Any]:
    return verify_artifact(intent["artifact_dir"], intent["artifact_sha256"])


def _typed_boundary(error: Exception) -> TGitError:
    """Paired evidence refusals are typed, never an internal error at the CLI."""
    if isinstance(error, PairError):
        return TGitError(error.code, "Paired stack publication evidence was refused.",
                         exit_code=getattr(error, "exit_code", EXIT_UNKNOWN),
                         details=error.details)
    code = getattr(error, "code", "stack_pair_evidence_unavailable")
    details = getattr(error, "details", None)
    return TGitError(code, "Paired stack publication evidence is unavailable.",
                     exit_code=getattr(error, "exit_code", EXIT_UNKNOWN),
                     details=details if isinstance(details, dict) else {})


def plan(intent: dict[str, Any], runner) -> dict[str, Any]:
    manifest = _manifest_for(intent)
    try:
        owner = OwnedStackPublisher(manifest, intent["pair_config_file"], runner)
        built = build_plan(intent, manifest, owner.linked)
    except (PairError, TGitlabError, EvidenceError) as error:
        raise _typed_boundary(error) from error
    payload = {**built, "schema": RESULT_SCHEMA, "command": "stack-publish",
               "ok": True, "planned": True, "read_only": True, "published": False,
               "artifact_sha256": intent["artifact_sha256"],
               "publication_plan": built["plan"], "next_actions": []}
    return payload


def publish(intent: dict[str, Any], runner, *, op_id: str | None = None,
            plan_sha256: str | None = None, state_dir: str | None = None) -> dict[str, Any]:
    if intent["authorize"] != AUTHORIZATION:
        _fail("stack_publish_authorization_required",
              "Apply requires authorize=['publish-rewrite'].",
              exit_code=EXIT_INVALID)
    if not isinstance(op_id, str) or not op_id:
        _fail("missing_op_id", "stack-publish apply requires a stable --op-id.")
    if not isinstance(plan_sha256, str) or not _DIGEST.fullmatch(plan_sha256):
        _fail("stack_publish_plan_digest_required",
              "Apply requires the exact reviewed publication plan SHA-256.")
    manifest = _manifest_for(intent)
    store = _store(state_dir or intent.get("state_dir"))
    try:
        with store.operation_lock(op_id):
            record = store.get_operation(op_id)
            if record and record.get("command") != "stack-publish":
                _fail("stack_publish_request_conflict",
                      "The same operation ID names a different operation.",
                      exit_code=EXIT_CONFLICT)
            if record:
                stored, layers = _stored_plan(record, intent, manifest, plan_sha256)
                if record.get("status") == "published":
                    # A completed replay is the stored receipt, not a fresh read.
                    return {**record["result"], "cached": True, "schema": RESULT_SCHEMA,
                            "command": "stack-publish", "op_id": op_id}
                owner = OwnedStackPublisher(manifest, intent["pair_config_file"], runner,
                                            resume=(stored, layers))
                _inspect_verified(manifest)
            else:
                owner = OwnedStackPublisher(manifest, intent["pair_config_file"], runner)
                _inspect_verified(manifest)
                stored = build_plan(intent, manifest, owner.linked)["plan"]
                if stored["publication_plan_sha256"] != plan_sha256:
                    _fail("stack_publish_plan_stale",
                          "The reviewed publication plan no longer matches.",
                          exit_code=EXIT_CONFLICT,
                          expected_sha256=plan_sha256,
                          observed_sha256=stored["publication_plan_sha256"])
                if not stored["publication_ready"]:
                    _fail("stack_publish_not_ready", "Remote publication readiness is unproven.",
                          exit_code=EXIT_BLOCKED, reason_code=stored["reason_code"])
            result = execute_plan(intent, manifest, stored, owner, store, op_id)
    except (PairError, TGitlabError, EvidenceError) as error:
        raise _typed_boundary(error) from error
    return {**result, "schema": RESULT_SCHEMA, "command": "stack-publish",
            "op_id": op_id}


def _stored_plan(record: dict[str, Any], intent: dict[str, Any],
                 manifest: dict[str, Any], plan_sha256: str) -> tuple[dict[str, Any],
                                                                     list[dict[str, Any]]]:
    """A resumed attempt reuses the reviewed plan instead of re-observing it.

    Live provider leases move as layers publish, so recomputing the plan after
    a partial publication would change its digest by design. The stored plan
    stays bound to the artifact, the authorization request and the ordered
    layers; every write still checks a fresh exact lease below.
    """
    plan = record.get("plan")
    if (not isinstance(plan, dict) or plan.get("publication_plan_sha256") != plan_sha256
            or plan.get("artifact_sha256") != intent["artifact_sha256"]
            or not isinstance(plan.get("steps"), list) or not plan["steps"]):
        _fail("stack_publish_request_conflict",
              "The stored operation does not match this artifact and plan digest.",
              exit_code=EXIT_CONFLICT)
    updates = {update["ref"]: update for update in manifest.get("updates", [])}
    if [step.get("ref") for step in plan["steps"]] != [update["ref"]
                                                       for update in manifest.get("updates", [])]:
        _fail("stack_publish_journal_mismatch",
              "The stored layer order differs from the verified artifact.",
              exit_code=EXIT_CONFLICT)
    for step in plan["steps"]:
        update = updates.get(step.get("ref"))
        if (update is None
                or update["new_sha"] != step.get("new_sha")
                or update["expected_old_sha"] != step.get("expected_old_sha")
                or update["new_base_sha"] != step.get("expected_target_sha")
                or update["tree_after"] != step.get("tree_after")):
            _fail("stack_artifact_parent_mismatch",
                  "The stored plan no longer matches the verified artifact.",
                  exit_code=EXIT_CONFLICT)
        for side in SIDES:
            row = (step.get("providers") or {}).get(side)
            if not isinstance(row, dict) or not isinstance(row.get("expected_old_sha"), str):
                _fail("stack_publish_journal_mismatch",
                      "The stored layer journal is incomplete.",
                      exit_code=EXIT_CONFLICT)
    return plan, _stored_layers(plan, record.get("layers"))


def _stored_layers(plan: dict[str, Any], layers: Any) -> list[dict[str, Any]]:
    """The resume binding trusts this journal, so re-prove its exact shape."""
    if (not isinstance(layers, list) or len(layers) != len(plan["steps"])
            or [row.get("ref") if isinstance(row, dict) else None for row in layers]
            != [step["ref"] for step in plan["steps"]]):
        _fail("stack_publish_journal_mismatch",
              "The stored layer journal differs from the reviewed plan.",
              exit_code=EXIT_CONFLICT)
    for step, layer in zip(plan["steps"], layers):
        for side in SIDES:
            row = (step.get("providers") or {}).get(side)
            child = (layer.get("providers") or {}).get(side)
            refused = child.get("refused", 0) if isinstance(child, dict) else None
            if (not isinstance(row, dict) or not isinstance(child, dict)
                    or not isinstance(child.get("child_id"), str)
                    or child.get("expected_old_sha") != row.get("expected_old_sha")
                    or child.get("desired_sha") != step.get("new_sha")
                    or child.get("expected_target_sha") != step.get("expected_target_sha")
                    or child.get("status") not in ("pending", "attempted", "unknown",
                                                   "applied", "refused")
                    or not isinstance(refused, int) or isinstance(refused, bool)
                    or not 0 <= refused):
                _fail("stack_publish_journal_mismatch",
                      "The stored layer journal is incomplete.",
                      exit_code=EXIT_CONFLICT)
    return layers


def _store(state_dir: str | None):
    from t_gitlab.state import StateStore

    return StateStore(retain_source.state_directory(state_dir))
