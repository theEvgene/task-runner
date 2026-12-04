"""Argv builders and execution for the existing Dell-to-Lenovo drivers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .deliver_config import resolve_selection
from .errors import EXIT_INVALID, TGitError
from .proc import Runner, last_json_object, run_json

SCRIPTS = Path(__file__).resolve().parents[1]
DELL = SCRIPTS / "dell_lan"


def _py() -> str:
    return sys.executable


def build_base_steps(config: dict[str, Any], runner: Runner,
                     token: str) -> list[dict[str, Any]]:
    prep = config["base_prepare"]
    shared = Path(str(config["shared"]))
    receipt_dir = Path(str(config["receipt_dir"]))
    command_file = receipt_dir / f"t-git-base-command-{token}.txt"
    request_name = f"base-request-{token}.json"
    request_argv = [_py(), str(DELL / "dell_request.py"), "base",
                    "--shared", str(shared), "--token", token,
                    "--lenovo-skill-dir", str(config["lenovo_skill_dir"]),
                    "--lenovo-checkout", str(prep["lenovo_checkout"]),
                    "--ref-full", str(prep["ref_full"]),
                    "--python", str(config["lenovo_python"]),
                    "--request-name", request_name,
                    "--command-file", str(command_file),
                    "--repo", str(prep["repo"])]
    if config.get("lenovo_driver_dir"):
        request_argv += ["--lenovo-driver-dir", str(config["lenovo_driver_dir"])]
    return [{"stage": "base-request", "argv": request_argv}]


def _submit_argv(config: dict[str, Any], facts: dict[str, Any],
                 receipt: Path, repos: Sequence[str]) -> list[str]:
    argv = [_py(), str(DELL / "dell_managed_submit.py"),
            "--queue", str(config["queue"]), "--key-file", str(config["key_file"]),
            "--key-format", str(config.get("key_format") or "raw"),
            "--request", str(facts["requestPath"]),
            "--request-sha256", str(facts["requestSha256"]),
            "--command-file", str(facts["commandFile"]),
            "--cwd", str(facts["expectedCwd"]),
            "--dialect", str(facts.get("dialect") or config["dialect"]),
            "--receipt-script-path", str(facts["receiptScriptPath"]),
            "--shared", str(config["shared"]),
            "--receipt", str(receipt)]
    for repo in repos:
        argv += ["--repo", str(repo)]
    if config.get("bridge_dir"):
        argv += ["--bridge-dir", str(config["bridge_dir"])]
    return argv


def execute_base(config: dict[str, Any], runner: Runner, token: str) -> dict[str, Any]:
    prep = config["base_prepare"]
    receipt_dir = Path(str(config["receipt_dir"]))
    request = run_json(runner, build_base_steps(config, runner, token)[0]["argv"],
                       what="base request")
    stages = [{"stage": "base-request", "result": request}]
    submit_receipt = receipt_dir / f"t-git-base-submit-{token}.json"
    submit = run_json(runner, _submit_argv(config, request, submit_receipt, [prep["repo"]]),
                      what="base submit")
    stages.append({"stage": "base-submit", "result": submit,
                   "receipt": str(submit_receipt)})
    job_id = str(submit.get("jobId") or "")
    imported = None
    if config.get("import_after", True) and job_id:
        import_receipt = receipt_dir / f"t-git-base-import-{token}.json"
        argv = [_py(), str(DELL / "dell_base_import.py"),
                "--queue", str(config["queue"]), "--key-file", str(config["key_file"]),
                "--key-format", str(config.get("key_format") or "raw"),
                "--job-id", job_id, "--shared", str(config["shared"]),
                "--repo", str(prep["repo"]), "--repo-out", str(prep["repo_out"]),
                "--branch", str(config.get("target_branch") or
                                 str(prep["ref_full"]).rsplit("/", 1)[-1]),
                "--provenance", str(config.get("provenance") or "fixture"),
                "--receipt", str(import_receipt)]
        if prep.get("expected_project"):
            argv += ["--expected-project", str(prep["expected_project"])]
        if config.get("bridge_dir"):
            argv += ["--bridge-dir", str(config["bridge_dir"])]
        imported = run_json(runner, argv, what="base import")
        stages.append({"stage": "base-import", "result": imported,
                       "receipt": str(import_receipt)})
    base_sha = (imported or {}).get("baseSha")
    payload = {"stages": stages, "jobId": job_id or None,
               "baseSha": base_sha,
               "reservation": (submit.get("reservation") or None),
               "repoOut": str(prep["repo_out"])}
    if base_sha and prep.get("task_worktree"):
        # The base import lands in repo_out; cutting the caller's task
        # worktree from the proven base SHA keeps one entry for the handoff.
        worktree = Path(str(prep["task_worktree"]))
        branch = str(prep["task_branch"])
        code, out, err = runner(["git", "-C", str(prep["repo_out"]), "worktree",
                                 "add", "-b", branch, str(worktree), base_sha])
        if code != 0:
            raise TGitError("worktree-create-failed",
                            "proven base could not be checked out as a task worktree",
                            exit_code=1,
                            details={"detail": (err or out).strip()[:300]})
        payload["worktree"] = {"path": str(worktree), "branch": branch,
                               "baseSha": base_sha}
    if not base_sha:
        payload["nextAction"] = ("submit the base request and import it with the same "
                                 "receipt_dir to obtain baseSha")
    return payload


def build_transfer_steps(config: dict[str, Any], runner: Runner,
                         token: str) -> list[dict[str, Any]]:
    sel = resolve_selection(config, runner)
    shared = Path(str(config["shared"]))
    receipt_dir = Path(str(config["receipt_dir"]))
    bundle = shared / f"transfer-{token}.bundle"
    manifest = shared / f"transfer-{token}.manifest.json"
    stage_receipt = receipt_dir / f"t-git-transfer-stage-{token}.json"
    steps = [{"stage": "stage", "argv": [
        _py(), str(DELL / "stage_bundle.py"),
        "--worktree", str(config["worktree"]), "--shared", str(shared),
        "--bundle-name", bundle.name, "--manifest-name", manifest.name,
        "--expected-tip", sel["commit"], "--ref", sel["branch"],
        "--receipt", str(stage_receipt)]}]
    command_file = receipt_dir / f"t-git-transfer-command-{token}.txt"
    request_name = f"transfer-request-{token}.json"
    argv = [_py(), str(DELL / "dell_request.py"), "transfer",
            "--dialect", str(config["dialect"]), "--shared", str(shared),
            "--token", token, "--python", str(config["lenovo_python"]),
            "--manifest", str(manifest), "--bundle", str(bundle),
            "--expected-base", sel["base"], "--expected-commit", sel["commit"],
            "--branch", sel["branch"], "--authorize", "import",
            "--lenovo-checkout", str(config["lenovo_checkout"]),
            "--lenovo-worktree", str(config["lenovo_worktree"]),
            "--request-name", request_name, "--command-file", str(command_file),
            "--repo", str(config["worktree"])]
    for key, flag in (("lenovo_driver_dir", "--lenovo-driver-dir"),
                      ("lenovo_skill_dir", "--lenovo-skill-dir"),
                      ("expected_previous", "--expected-previous")):
        if config.get(key):
            argv += [flag, str(config[key])]
    steps.append({"stage": "transfer-request", "argv": argv})
    return steps


def execute_transfer(config: dict[str, Any], runner: Runner, token: str) -> dict[str, Any]:
    sel = resolve_selection(config, runner)
    stage_step, request_step = build_transfer_steps(config, runner, token)
    stage = run_json(runner, stage_step["argv"], what="bundle stage")
    request = run_json(runner, request_step["argv"], what="transfer request")
    receipt_dir = Path(str(config["receipt_dir"]))
    submit_receipt = receipt_dir / f"t-git-transfer-submit-{token}.json"
    repos = [Path(str(config["worktree"]))]
    submit = run_json(runner, _submit_argv(config, request, submit_receipt, repos),
                      what="transfer submit")
    job_id = str(submit.get("jobId") or "")
    readback_receipt = receipt_dir / f"t-git-transfer-readback-{token}.json"
    readback = None
    if job_id:
        argv = [_py(), str(DELL / "dell_readback.py"),
                "--repo", str(config["worktree"]), "--expected-base", sel["base"],
                "--task-commit", sel["commit"], "--worktree", str(config["worktree"]),
                "--bundle-manifest", str(Path(str(config["shared"])) /
                                         f"transfer-{token}.manifest.json"),
                "--bundle-dir", str(config["shared"]), "--shared", str(config["shared"]),
                "--queue", str(config["queue"]), "--key-file", str(config["key_file"]),
                "--job-id", job_id, "--project", str(config["project"]),
                "--source-branch", sel["branch"], "--target-branch", str(config["target_branch"]),
                "--provenance", str(config.get("provenance") or "fixture"),
                "--receipt", str(readback_receipt)]
        readback = run_json(runner, argv, what="transfer readback")
    return {"selection": sel, "jobId": job_id or None,
            "stage": stage, "request": request, "submit": submit,
            "readback": readback, "transferOnly": True, "published": False}


def execute_branch(config: dict[str, Any], runner: Runner, token: str) -> dict[str, Any]:
    sel = resolve_selection(config, runner)
    receipt_dir = Path(str(config["receipt_dir"]))
    cfg_path = receipt_dir / f"t-git-branch-config-{token}.json"
    branch_config = {
        "worktree": str(config["worktree"]), "shared": str(config["shared"]),
        "queue": str(config["queue"]), "key_file": str(config["key_file"]),
        "key_format": str(config.get("key_format") or "raw"),
        "receipt_dir": str(receipt_dir), "commit": sel["commit"], "base": sel["base"],
        "branch": sel["branch"], "target_branch": str(config["target_branch"]),
        "host": str(config["host"]), "project": str(config["project"]),
        "dialect": str(config["dialect"]),
        "lenovo_skill_dir": str(config["lenovo_skill_dir"]),
        "lenovo_python": str(config["lenovo_python"]),
        "lenovo_checkout": str(config["lenovo_checkout"]),
        "lenovo_worktree": str(config["lenovo_worktree"]),
    }
    for key in ("lenovo_driver_dir", "expected_previous", "expected_remote_sha",
                "bridge_dir", "operation_id"):
        if config.get(key):
            branch_config[key] = config[key]
    if config.get("isolated_push"):
        branch_config["isolated_push"] = True
    if config.get("fetch_timeout"):
        branch_config["fetch_timeout"] = config["fetch_timeout"]
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(branch_config, ensure_ascii=False,
                                   separators=(",", ":")) + "\n", encoding="utf-8")
    argv = [_py(), str(DELL / "branch_push.py"), "--config", str(cfg_path)]
    if config.get("job_id"):
        argv += ["--job-id", str(config["job_id"])]
    if config.get("reconcile"):
        argv += ["--reconcile"]
    code, out, err = runner(argv)
    result = last_json_object(out)
    if result is None:
        raise TGitError("driver-no-result", f"branch publish returned no JSON (exit {code})",
                        exit_code=EXIT_INVALID,
                        details={"detail": (err or out).strip()[:300]})
    return {"selection": sel, "config": str(cfg_path), "result": result,
            "published": result.get("outcome") == "published",
            "mrCreated": False, "exit": code}
