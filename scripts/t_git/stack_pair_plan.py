"""Read-only stack-to-provider binding and ordered publication evidence."""

from __future__ import annotations

from pathlib import Path

from .pair_contract import PairError, digest

SIDES = ("github", "gitlab")


def _prepare(stack, links, adapter_factory):
    """Validate identities, routes and every explicit pair config first."""
    nodes = stack["branches"]
    entries = links.get("pairs") if isinstance(links, dict) else None
    if (not isinstance(links, dict) or set(links) != {"schema", "pairs"}
            or links.get("schema") != "t-git-stack-pairs/1" or not isinstance(entries, dict)
            or set(entries) != {node["ref"] for node in nodes}
            or any(not isinstance(path, str) or not Path(path).is_absolute() for path in entries.values())):
        raise PairError("stack_pair_config_invalid", 2)
    if len({Path(path).resolve() for path in entries.values()}) != len(entries):
        raise PairError("stack_pair_config_duplicate", 2)
    prepared, identities, common_route = [], set(), None
    # Validate all explicit configurations before the first provider call.
    for node in nodes:
        ref = node["ref"]
        adapter = adapter_factory(entries[ref])
        binding = adapter.binding
        if (Path(adapter.repo).resolve() != Path(stack["repo"]).resolve()
                or binding.get("source_branch") != ref.removeprefix("refs/heads/")
                or binding.get("target_branch") != node["parent_ref"].removeprefix("refs/heads/")
                or binding.get("authorize") != []):
            raise PairError("stack_pair_binding_mismatch", ref=ref)
        route = tuple(binding.get(key) for key in ("mapping_sha256", "bridge_config_sha256", "route_sha256"))
        pair = adapter.pair
        route += (pair["github"]["host"], pair["github"]["repo"],
                  pair["gitlab"]["host"], pair["gitlab"]["project"])
        if common_route is None:
            common_route = route
        if route != common_route or any(value is None for value in route):
            raise PairError("stack_pair_route_mismatch", ref=ref)
        urls = (binding["github_pr"], binding["gitlab_mr"])
        if any(url in identities for url in urls):
            raise PairError("stack_pair_identity_duplicate", ref=ref)
        identities.update(urls)
        prepared.append((node, adapter))
    return prepared


def _snapshot(adapter, ref):
    snapshot = adapter.observe()
    if not isinstance(snapshot, dict) or set(snapshot) != set(SIDES):
        raise PairError("stack_pair_evidence_unavailable", 3, ref=ref)
    return snapshot


def bind_stack(stack, links, adapter_factory):
    """The local DAG was already validated by stack-inspect; require exact pairs."""
    prepared = _prepare(stack, links, adapter_factory)
    observations = []
    for node, adapter in prepared:
        ref = node["ref"]
        snapshot = _snapshot(adapter, ref)
        for side, row in snapshot.items():
            expected = {"url": adapter.binding["github_pr" if side == "github" else "gitlab_mr"],
                        "state": "open", "source_branch": ref.removeprefix("refs/heads/"),
                        "target_branch": node["parent_ref"].removeprefix("refs/heads/"),
                        "head_sha": node["head_sha"], "source_sha": node["head_sha"],
                        "target_sha": node["current_parent_sha"]}
            for field, value in expected.items():
                if row.get(field) != value:
                    raise PairError("stack_pair_pin_mismatch", ref=ref, side=side, field=field,
                                    expected=value, observed=row.get(field))
        observations.append({"ref": ref, "parent_ref": node["parent_ref"],
                             "binding": adapter.binding, "snapshot": snapshot})
    evidence = {"base": stack["base"], "pairs": observations}
    return {**evidence, "pair_evidence_sha256": digest(evidence), "read_only": True}


def bind_stack_resume(stack, links, adapter_factory, plan, layers):
    """Bind a resumed publication to the stored plan and real provider progress.

    The pre-publication pin equality above is a planning precondition: after a
    partial success a provider legitimately holds the planned head, so it can
    no longer be re-asserted.  This binding keeps the same immutable identity,
    private route and pair-config proofs, revalidates the persisted plan and
    journal, and allows an already-progressed head only where the journal says
    this operation dispatched, behind an exact live head and target guard.  A
    fresh plan keeps using ``bind_stack``; nothing here accepts an unfamiliar
    ref, a foreign route or a journal that disagrees with the plan.
    """
    prepared = _prepare(stack, links, adapter_factory)
    steps = plan.get("steps") if isinstance(plan, dict) else None
    refs = ([step.get("ref") if isinstance(step, dict) else None for step in steps]
            if isinstance(steps, list) else None)
    journal = ([row.get("ref") if isinstance(row, dict) else None for row in layers]
               if isinstance(layers, list) else None)
    if (not refs or not journal or refs != journal
            or set(refs) != {node["ref"] for node in stack["branches"]}):
        raise PairError("stack_pair_resume_plan_mismatch", 4)
    stored = {step["ref"]: (step, layer) for step, layer in zip(steps, layers)}
    for step, layer in zip(steps, layers):
        for side in SIDES:
            _resume_plan_row(step, layer, side)
    observations = []
    for node, adapter in prepared:
        ref = node["ref"]
        step, layer = stored[ref]
        snapshot = _snapshot(adapter, ref)
        for side in SIDES:
            _resume_row(ref, node, step, layer, side, snapshot[side], adapter)
        observations.append({"ref": ref, "parent_ref": node["parent_ref"],
                             "binding": adapter.binding, "snapshot": snapshot})
    evidence = {"base": stack["base"], "pairs": observations}
    return {**evidence, "pair_evidence_sha256": digest(evidence), "read_only": True}


def _resume_plan_row(step, layer, side):
    """The persisted journal must still describe exactly this planned child."""
    providers = step.get("providers") if isinstance(step.get("providers"), dict) else {}
    planned = providers.get(side)
    children = layer.get("providers") if isinstance(layer, dict) else None
    child = children.get(side) if isinstance(children, dict) else None
    if (not isinstance(planned, dict) or not isinstance(child, dict)
            or not isinstance(child.get("expected_old_sha"), str)
            or child.get("expected_old_sha") != planned.get("expected_old_sha")
            or child.get("desired_sha") != step.get("new_sha")
            or child.get("expected_target_sha") != step.get("expected_target_sha")):
        raise PairError("stack_pair_resume_plan_mismatch", 4, ref=step.get("ref"), side=side)


def _resume_row(ref, node, step, layer, side, row, adapter):
    if not isinstance(row, dict):
        raise PairError("stack_pair_evidence_unavailable", 3, ref=ref, side=side)
    _resume_plan_row(step, layer, side)
    child = layer["providers"][side]
    for field, value in (("url", adapter.binding["github_pr" if side == "github" else "gitlab_mr"]),
                         ("source_branch", ref.removeprefix("refs/heads/")),
                         ("target_branch", node["parent_ref"].removeprefix("refs/heads/"))):
        if row.get(field) != value:
            raise PairError("stack_pair_pin_mismatch", ref=ref, side=side, field=field,
                            expected=value, observed=row.get(field))
    if row.get("state") != "open":
        raise PairError("stack_pair_resume_not_open", 4, ref=ref, side=side,
                        state=row.get("state"))
    old, new = child["expected_old_sha"], child["desired_sha"]
    progressed = child.get("status") in ("applied", "attempted", "unknown") or bool(child.get("attempts"))
    source, head, target = row.get("source_sha"), row.get("head_sha"), row.get("target_sha")
    if head != source or source not in ({old, new} if progressed else {old}):
        raise PairError("stack_pair_resume_head_drift", 4, ref=ref, side=side,
                        expected_old_sha=old, expected_new_sha=new,
                        progressed=progressed, observed_head=head, observed_source=source)
    if progressed and target != step.get("expected_target_sha"):
        raise PairError("stack_pair_resume_target_drift", 4, ref=ref, side=side,
                        expected=step.get("expected_target_sha"), observed=target)


def publication_plan(stack, manifest, linked, artifact_sha256):
    """Plan exact old/new refs in DAG order; this is never an apply receipt."""
    nodes = {node["ref"]: node for node in stack["branches"]}
    pairs = {entry["ref"]: entry for entry in linked["pairs"]}
    heads = {stack["base"]["ref"]: stack["base"]["sha"]}
    heads.update({ref: node["head_sha"] for ref, node in nodes.items()})
    selected = {update["ref"] for update in manifest["updates"]}
    visited, steps = set(), []
    for update in manifest["updates"]:
        ref = update["ref"]
        node = nodes.get(ref)
        if (node is None or ref in visited or update["expected_old_sha"] != node["head_sha"]
                or update["parent_ref"] != node["parent_ref"] or update["old_base_sha"] != node["parent_sha"]):
            raise PairError("stack_artifact_pair_mismatch", ref=ref)
        parent = node["parent_ref"]
        if parent in selected and parent not in visited:
            raise PairError("stack_artifact_dependency_order", ref=ref)
        # A squash must not secretly rebase a stale parent. The plan is
        # publishable only if the prepared base matches the live/published parent.
        if update["new_base_sha"] != heads[parent]:
            raise PairError("stack_artifact_parent_mismatch", ref=ref,
                            expected=heads[parent], observed=update["new_base_sha"])
        rows = pairs[ref]["snapshot"]
        steps.append({"ref": ref, "parent_ref": parent, "expected_target_sha": heads[parent],
                      "expected_old_sha": update["expected_old_sha"], "new_sha": update["new_sha"],
                      "tree_before": update["tree_before"], "tree_after": update["tree_after"],
                      "changed": update["changed"],
                      "providers": {side: {"url": row["url"], "source_branch": row["source_branch"],
                                            "expected_old_sha": row["source_sha"]}
                                    for side, row in rows.items()}})
        visited.add(ref)
        heads[ref] = update["new_sha"]
    plan = {"pair_evidence_sha256": linked["pair_evidence_sha256"],
            "artifact_sha256": artifact_sha256, "steps": steps,
            "unselected_descendants": manifest["unselected_descendants"]}
    return {**plan, "publication_plan_sha256": digest(plan), "publication_ready": False,
            "published": False, "reason_code": "stack_paired_publication_owner_unavailable",
            "requires": ["fresh per-provider leases", "verified rewritten-history Lenovo owner",
                         "durable per-layer same-op publication and readback"]}
