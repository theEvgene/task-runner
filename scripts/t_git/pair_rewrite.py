"""Rewritten-history mechanics shared by the paired provider paths.

The adapter keeps its fast-forward path. This module owns only the extra
rewrite mechanics: the verified artifact objects must exist locally before a
GitHub push, and the signed Lenovo branch delivery must carry the exact
rewrite proof. Both stay under the same exact old-SHA lease.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .pair_contract import PairError


def github_remote(config):
    remote = config.get("github_remote")
    if not isinstance(remote, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", remote):
        raise PairError("github_remote_required", 2)
    return remote


def delivery_settings(config):
    from .deliver_config import _absolute

    owned = config.get("delivery")
    required = {"lenovo_checkout", "lenovo_worktree", "receipt_dir", "dialect"}
    if (not isinstance(owned, dict) or set(owned) != required
            or any(not _absolute(owned[key]) for key in required - {"dialect"})
            or owned["dialect"] not in ("cmd", "powershell")):
        raise PairError("gitlab_owned_delivery_required", 2)
    return owned


def owned_delivery(config, route, repo):
    owned = delivery_settings(config)
    if not route.get("shared_dell_dir"):
        raise PairError("gitlab_owned_delivery_required", 2)
    receipt = Path(owned["receipt_dir"])
    shared = Path(route["shared_dell_dir"])
    if (not receipt.is_absolute() or receipt.resolve().is_relative_to(repo)
            or receipt.resolve().is_relative_to(shared.resolve())):
        raise PairError("pair_receipt_path_unproven", 2)
    return owned


def import_objects(repo, runner, action: dict[str, Any], branch: str, new: str) -> None:
    """Copy the verified artifact commit into the repo without moving a ref."""
    source = action.get("worktree")
    if not isinstance(source, str) or not Path(source).is_absolute() or not Path(source).is_dir():
        raise PairError("stack_rewrite_worktree_required", 2)
    git = ["git", "-C", str(repo)]
    code, _, _ = runner(git + ["cat-file", "-e", f"{new}^{{commit}}"])
    if code == 0:
        return
    code, out, _ = runner(["git", "-C", source, "rev-parse", "--verify",
                           f"refs/heads/{branch}^{{commit}}"])
    if code != 0 or out.strip().lower() != new:
        raise PairError("stack_rewrite_artifact_ref_mismatch", 2)
    code, _, _ = runner(git + ["fetch", "--quiet", "--no-tags", source,
                               f"refs/heads/{branch}"])
    if code != 0:
        raise PairError("stack_rewrite_objects_unavailable", 2)
    code, _, _ = runner(git + ["cat-file", "-e", f"{new}^{{commit}}"])
    if code != 0:
        raise PairError("stack_rewrite_objects_unavailable", 3)


def branch_delivery(route, pair, repo, owned: dict[str, Any], action: dict[str, Any],
                    before: dict[str, Any], child: str, rewrite: bool) -> dict[str, Any]:
    """Build the existing signed branch-publisher config for this layer."""
    old, new = action["expected_old_sha"], action["desired_sha"]
    identity, gl = pair["gitlab"], before["gitlab"]
    delivery = {**owned, "intent": "branch",
                "authorize": (["import", "push", "publish-rewrite"] if rewrite
                              else ["import", "push"]),
                "worktree": str(action.get("worktree") or repo),
                "branch": gl["source_branch"], "target_branch": gl["target_branch"],
                "host": identity["host"], "project": identity["project"],
                "base": gl["target_sha"], "commit": new, "selection": {"commit": new},
                "expected_previous": old, "expected_remote_sha": old,
                "operation_id": child, "shared": route["shared_dell_dir"],
                "queue": route["queue_dir"], "key_file": route["key_file"],
                "key_format": route["key_format"], "lenovo_python": route["lenovo_python"],
                "lenovo_skill_dir": route["lenovo_checkout"]}
    if old is None:
        delivery["create_only"] = True
    if rewrite:
        delivery.update({
            "history": "rewritten",
            "rewrite": {"artifact_sha256": action["artifact_sha256"],
                        "plan_sha256": action["publication_plan_sha256"],
                        "expected_old_sha": old,
                        "expected_base_sha": action["expected_target_sha"],
                        "tree_sha": action["tree_sha"]},
        })
    return delivery
