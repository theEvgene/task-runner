"""Preserve the original GitHub head while a caller obtains the GitLab approval.

This intent does not merge or claim that GitLab approval was checked. The caller
uses it after canonical merge-mr reports a missing required approval. A durable
attempt marker precedes the only POST; recovery only reads the same reference.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from t_gitlab.models import TGitlabError, validate_branch, validate_op_id, validate_sha
from t_gitlab.state import StateStore, request_digest

from .compare import validate_pair
from .errors import EXIT_CONFLICT, EXIT_UNKNOWN, TGitError, next_action
from .github_source import GitHubSource
from .readers import verify_github_repo

SCHEMA = "t-git-retain-source/1"


def state_directory(explicit=None) -> Path:
    return Path(explicit or Path.home() / ".config" / "task-runner" / "t-git").resolve()


def _resume_action(op_id: str) -> dict:
    return next_action("resume", "t-git retain-source",
                       "Read back the same operation; do not submit another create request", op_id=op_id)


def cli_resume_actions(result: dict, *, config: str, op_id: str, state_dir=None) -> dict:
    """Bind follow-up argv to the original config and durable journal location."""
    actions = []
    for action in result.get("next_actions", []):
        if action.get("kind") == "resume" and action.get("command") == "t-git retain-source":
            action = {**action, "args": {"config": config, "op_id": op_id,
                                       "state_dir": str(state_directory(state_dir))}}
        actions.append(action)
    return {**result, "next_actions": actions}


def load_config(path: str | None) -> dict:
    if not path or not Path(path).is_absolute():
        raise TGitError("invalid_config", "--config must be an absolute JSON file path")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise TGitError("invalid_config", "Cannot read JSON config") from error
    if not isinstance(data, dict):
        raise TGitError("invalid_config", "Expected a JSON object")
    return data


def _validate(config: dict) -> tuple[dict, str, str]:
    allowed = {"schema", "github_pr", "gitlab_mr", "mapping_file",
               "expected_head_sha", "source_branch", "authorize"}
    if (config.get("schema") != SCHEMA or set(config) - allowed
            or config.get("authorize") != ["restore-source"]):
        raise TGitError("invalid_config", "Use t-git-retain-source/1 and authorize=['restore-source']")
    for key in allowed - {"authorize"}:
        if not isinstance(config.get(key), str) or not config[key]:
            raise TGitError("invalid_config", f"{key} must be a nonempty string")
    if not Path(config["mapping_file"]).is_absolute():
        raise TGitError("invalid_config", "mapping_file must be absolute")
    try:
        sha = validate_sha(config["expected_head_sha"])
        branch = validate_branch(config["source_branch"])
    except TGitlabError as error:
        raise TGitError(error.code, error.message) from error
    if (sha != config["expected_head_sha"] or branch != config["source_branch"]
            or branch == "HEAD" or "//" in branch or branch.endswith(".")
            or any(part.startswith(".") or part.endswith(".lock")
                   for part in branch.split("/"))):
        raise TGitError("invalid_source_ref", "Use an exact SHA and a valid explicit branch name")
    pair = validate_pair(config["mapping_file"], config["gitlab_mr"], config["github_pr"])
    return pair, branch, sha


def _result(op_id: str, pair: dict, branch: str, sha: str, *, outcome: str,
            observed: str | None, acknowledged: bool = False,
            observation_error: str | None = None) -> dict:
    ok = outcome == "source_preserved"
    code = 0 if ok else EXIT_CONFLICT if outcome == "source_branch_name_conflict" else EXIT_UNKNOWN
    actions = [next_action(
        "input", "input", "Obtain the required GitLab approval, then recheck merge-mr at its exact head",
        gitlab_mr=pair["gitlab"]["url"], original_github_head_sha=sha)] if ok else (
            [next_action("input", "input",
                         "Resolve the occupied original source name explicitly; no branch was overwritten",
                         op_id=op_id, source_branch=branch, expected_sha=sha, observed_sha=observed)]
            if code == EXIT_CONFLICT else [_resume_action(op_id)])
    return {"schema": SCHEMA, "command": "retain-source", "op_id": op_id,
            "ok": ok, "exit_code": code, "outcome": outcome,
            "github_pr": pair["github"]["url"], "gitlab_mr": pair["gitlab"]["url"],
            "source_branch": branch, "expected_head_sha": sha, "observed_sha": observed,
            "creation_acknowledged": acknowledged, "merge_completed": False,
            "observation_error": observation_error,
            "observed_at": datetime.now(timezone.utc).isoformat(), "next_actions": actions}


def retain(config: dict, *, op_id: str, runner, state_dir=None, plan=False) -> tuple[dict, int]:
    pair, branch, sha = _validate(config)
    try:
        if not isinstance(op_id, str) or validate_op_id(op_id) != op_id:
            raise TGitError("invalid_op_id", "--op-id must be exact, without surrounding whitespace")
    except TGitlabError as error:
        raise TGitError(error.code, error.message) from error
    binding = {"schema": SCHEMA, "github": pair["github"], "gitlab": pair["gitlab"],
               "branch": branch, "sha": sha, "mirror": pair["mirror"].lower()}
    digest = request_digest(binding)
    if plan:
        return {"schema": SCHEMA, "command": "retain-source", "op_id": op_id,
                "ok": True, "planned": True, "exit_code": 0, "request": binding,
                "steps": ["verify-private-mirror", "verify-original-merged-pr-head",
                          "read-exact-ref", "create-only-if-404", "readback-exact-ref"],
                "remote_evidence": "not-read", "next_actions": []}, 0
    store = StateStore(state_directory(state_dir))
    attempted = False
    try:
        with store.operation_lock(op_id):
            old = store.get_operation(op_id)
            if old and (old.get("command") != "retain-source" or old.get("request_digest") != digest):
                raise TGitError("operation_request_conflict", "Operation ID belongs to another request",
                                exit_code=EXIT_CONFLICT)
            if old and old.get("status") == "completed":
                cached = {**old["result"], "cached": True}
                return cached, cached["exit_code"]
            attempted = bool((old or {}).get("attempted"))
            try:
                verify_github_repo(pair["github"]["host"], pair["github"]["repo"], runner)
            except (OSError, subprocess.SubprocessError) as error:
                raise TGitError("github_repo_unavailable", "Cannot verify the private mirror",
                                exit_code=EXIT_UNKNOWN) from error
            api = GitHubSource(pair["github"], runner)
            api.merged_pr(branch, sha)
            acknowledged = bool((old or {}).get("creation_acknowledged"))
            observation_error = None
            try:
                observed = api.ref_sha(branch)
            except TGitError as error:
                if not attempted:
                    raise
                observed, observation_error = None, error.code
            if observed is None and not attempted:
                # Check source identity again immediately before the single create.
                api.merged_pr(branch, sha)
                store.upsert_operation(op_id, {"command": "retain-source", "request_digest": digest,
                                              "request": binding, "status": "in_progress",
                                              "attempted": True})
                attempted = True
                try:
                    acknowledged = api.create_ref(branch, sha)
                    store.upsert_operation(op_id, {"creation_acknowledged": acknowledged})
                except TGitError:
                    # A lost response may follow a successful POST. Only read back.
                    acknowledged = False
                try:
                    observed = api.ref_sha(branch)
                except TGitError as error:
                    observed, observation_error = None, error.code
            outcome = ("source_preserved" if observed == sha else
                       "source_branch_name_conflict" if observed is not None else "creation_unknown")
            result = _result(op_id, pair, branch, sha, outcome=outcome,
                             observed=observed, acknowledged=acknowledged,
                             observation_error=observation_error)
            store.upsert_operation(op_id, {"command": "retain-source", "request_digest": digest,
                                          "request": binding, "status": "completed" if result["ok"] else "blocked",
                                          "result": result})
            return result, result["exit_code"]
    except TGitError as error:
        if attempted and not any(action.get("kind") == "resume" for action in error.next_actions):
            error.next_actions.append(_resume_action(op_id))
        raise
    except TGitlabError as error:
        raise TGitError(error.code, error.message,
                        exit_code=EXIT_UNKNOWN if attempted else error.exit_code,
                        next_actions=[_resume_action(op_id)] if attempted else []) from error
