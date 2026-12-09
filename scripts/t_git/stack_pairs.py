"""Read-only paired stack integration through the canonical pair adapter."""
from . import retain_source, stack
from .errors import TGitError
from .pair_adapter import PairAdapter
from .pair_contract import PairError
from .stack_pair_plan import bind_stack, publication_plan
from t_gitlab.models import TGitlabError
from t_gitlab.pair_state import EvidenceError


def linked_stack(config, info, pair_config, runner):
    try:
        evidence = bind_stack(info, retain_source.load_config(pair_config),
                              lambda path: PairAdapter(path, "stack-inspect", runner))
        if stack.inspect(config) != info:
            raise PairError("stack_local_drift")
        return {"paired_stack": evidence}
    except PairError as error:
        raise TGitError(error.code, "Paired stack proof unavailable.",
                        exit_code=error.exit_code, details=error.details) from error
    except (TGitlabError, EvidenceError) as error:
        raise TGitError("stack_pair_evidence_unavailable", "Paired stack provider evidence unavailable.",
                        exit_code=3) from error


def linked_artifact(manifest, artifact_sha256, pair_config, runner):
    config = {"schema": "t-git-stack-config/1", "repo": manifest["source_repo"],
              "base": manifest["base"], "branches": manifest["source_branches"]}
    info = stack.inspect(config)
    if not info["worktree_clean"]:
        raise TGitError("stack-dirty-worktree", "Paired publication plan requires a clean source worktree.",
                        exit_code=4)
    result = linked_stack(config, info, pair_config, runner)
    try:
        result["publication_plan"] = publication_plan(info, manifest, result["paired_stack"], artifact_sha256)
    except PairError as error:
        raise TGitError(error.code, "Prepared stack cannot be bound to the paired publication plan.",
                        exit_code=error.exit_code, details=error.details) from error
    return result
