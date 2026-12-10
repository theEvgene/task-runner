"""t-git sync-base: explicit GitLab remote -> private mirror fast-forward."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sys
import tempfile
from pathlib import Path

from t_gitlab.models import TGitlabError, validate_op_id
from t_gitlab.state import StateStore

from .errors import TGitError
from .github_source import GitHubSource
from .pair_core import GitEvidence, PairError, github_push_args
from .readers import verify_github_repo
from .retain_source import state_directory
from .stack_git import Git
from .sync_base_core import SCHEMA, SyncError, sync
from .sync_base_source import PINS, acquire

MIRROR = Path(__file__).resolve().parents[1] / "mirror_mr"
if str(MIRROR) not in sys.path:
    sys.path.insert(0, str(MIRROR))
from mirror_mr_common import Stop, load_mapping, resolve_mirror  # noqa: E402


def require(condition, reason, code=2):
    if not condition:
        raise SyncError(reason, code)


def file_bytes(path):
    require(isinstance(path, str) and Path(path).is_absolute(), "absolute-file-required")
    try:
        data = Path(path).read_bytes()
    except OSError as error:
        raise SyncError("config-unreadable", 2) from error
    require(len(data) <= 1024 * 1024, "config-too-large")
    return data


def sha_file(path):
    return hashlib.sha256(file_bytes(path)).hexdigest()


def absolute(path):
    require(isinstance(path, str) and Path(path).is_absolute(), "absolute-path-required")
    return Path(path).resolve()


def identity(remote):
    require(isinstance(remote, str), "gitlab-remote-invalid")
    match = re.fullmatch(r"https://([A-Za-z0-9.-]+(?::[0-9]{1,5})?)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)", remote)
    require(match is not None, "gitlab-remote-invalid")
    project = match[2].removesuffix(".git")
    require(all(part not in ("", ".", "..") for part in project.split("/")), "gitlab-project-invalid")
    return match[1].lower(), project


def load_config(path):
    raw = file_bytes(path)
    try:
        c = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeError) as error:
        raise SyncError("config-invalid", 2) from error
    fields = {"schema", "gitlab_remote", "github_host", "github_repo", "mapping_file", "branch",
              "anchor_repo", "local_repos", "github", "authorize", "first_import"}
    require(isinstance(c, dict) and set(c) == fields and c["schema"] == SCHEMA, "config-invalid")
    require(c["authorize"] == ["sync-base"], "authorization-required")
    require(isinstance(c["github_host"], str) and re.fullmatch(r"[A-Za-z0-9.-]+", c["github_host"]), "github-host-invalid")
    require(isinstance(c["github_repo"], str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", c["github_repo"]), "github-repo-invalid")
    require(all(part not in (".", "..") for part in c["github_repo"].split("/")), "github-repo-invalid")
    require(isinstance(c["branch"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", c["branch"])
            and ".." not in c["branch"], "branch-invalid")
    require(isinstance(c["local_repos"], list) and len(c["local_repos"]) <= 8 and type(c["github"]) is bool
            and (c["github"] or c["local_repos"]), "targets-required")
    c["anchor_repo"] = str(absolute(c["anchor_repo"]))
    c["local_repos"] = [str(absolute(p)) for p in c["local_repos"]]
    require(len(set(c["local_repos"])) == len(c["local_repos"]), "duplicate-target")
    require(all(Path(p).is_dir() for p in [c["anchor_repo"], *c["local_repos"]]), "local-repo-required")
    first = c["first_import"]
    required = {"queue", "shared", "key_file", *PINS}
    require(isinstance(first, dict) and required <= set(first) and not set(first) - required - {"bridge_dir", "key_format", "provenance"}, "first-import-config-invalid")
    require(first.get("key_format", "raw") in ("raw", "base64") and first.get("provenance", "live") in ("live", "fixture"), "first-import-config-invalid")
    for key in ("queue", "shared", "key_file", "bridge_dir"):
        if key in first:
            first[key] = str(absolute(first[key]))
    host, project = identity(c["gitlab_remote"])
    mapping_sha = sha_file(c["mapping_file"])
    try:
        mirror = resolve_mirror(load_mapping(Path(c["mapping_file"])), host, project)
    except Stop as error:
        raise SyncError("private-mirror-mapping-unproven", 4) from error
    require(mirror.lower() == c["github_repo"].lower(), "private-mirror-mapping-mismatch", 4)
    c["github_host"] = c["github_host"].lower()
    binding = {"schema": SCHEMA, "config_sha256": hashlib.sha256(raw).hexdigest(),
               "mapping_sha256": mapping_sha, "gitlab_remote": c["gitlab_remote"], "project": project,
               "github_repo": c["github_repo"], "github_host": c["github_host"], "branch": c["branch"],
               "github": c["github"], "local_repos": c["local_repos"]}
    return c, binding


class Adapter:
    def __init__(self, path, config, binding, runner):
        self.path, self.config, self.binding, self.runner = path, config, binding, runner
        self.ref = "refs/heads/" + config["branch"]
        self.targets = (["github"] if config["github"] else []) + config["local_repos"]
        self.github_url = f"https://{config['github_host']}/{config['github_repo']}.git"
        self.api = GitHubSource({"host": config["github_host"], "repo": config["github_repo"]}, runner)
        self._git(Path(config["anchor_repo"]), "check-ref-format", self.ref)
        self.check_inputs()

    def check_inputs(self):
        if sha_file(self.path) != self.binding["config_sha256"] or sha_file(self.config["mapping_file"]) != self.binding["mapping_sha256"]:
            raise SyncError("input-changed")
        verify_github_repo(self.config["github_host"], self.config["github_repo"], self.runner)

    def _git(self, repo, *args, allowed=(0,)):
        try:
            code, out, _ = self.runner(["git", "-C", str(repo), *args])
        except (OSError, RuntimeError) as error:
            raise SyncError("git-unavailable", 3) from error
        if code not in allowed:
            raise SyncError("git-refused", 4, operation=args[0], git_exit=code)
        return code, out

    def _head(self, repo, ref):
        code, out = self._git(repo, "show-ref", "--verify", "--hash", ref, allowed=(0, 1, 128))
        value = out.strip()
        require(code == 0 and re.fullmatch(r"[0-9a-f]{40}", value), "local-ref-unverified", 4)
        return value

    def _repo_identity(self, repo):
        _, bare = self._git(repo, "rev-parse", "--is-bare-repository")
        bare = bare.strip()
        require(bare in ("true", "false"), "local-repo-unverified", 4)
        _, top = self._git(repo, "rev-parse", "--absolute-git-dir" if bare == "true" else "--show-toplevel")
        require(Path(top.strip()).resolve() == Path(repo), "local-repo-unbound", 4)
        _, common = self._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        require(Path(common.strip()).is_absolute(), "local-repo-unbound", 4)
        _, urls = self._git(repo, "remote", "get-url", "--all", "origin")
        expected = {self.github_url, self.github_url.removesuffix(".git"), self.config["gitlab_remote"],
                    self.config["gitlab_remote"].removesuffix(".git")}
        require(len(urls.splitlines()) == 1 and urls.strip() in expected, "local-repo-mapping-mismatch", 4)
        return bare == "true", str(Path(common.strip()).resolve())

    def local(self, repo):
        bare, common = self._repo_identity(repo)
        old = self._head(repo, self.ref)
        code, _ = self._git(repo, "symbolic-ref", "-q", self.ref, allowed=(0, 1))
        require(code == 1, "symbolic-target-ref", 4)
        _, worktrees = self._git(repo, "worktree", "list", "--porcelain", "-z")
        require("worktree " in worktrees, "worktree-list-unverified", 4)
        checked = "branch " + self.ref in worktrees.split("\0")
        dirty = False
        if not bare:
            _, status = self._git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
            dirty = bool(status)
        return {"sha": old, "blocker": "dirty-worktree" if dirty else "target-checked-out" if checked else None,
                "common_dir": common, "checked_out": checked, "dirty": dirty}

    def observe(self):
        self.check_inputs()
        github = self.api.ref_sha(self.config["branch"])
        require(github is not None, "github-ref-unavailable", 3)
        local = {repo: self.local(repo) for repo in self.config["local_repos"]}
        require(len({row["common_dir"] for row in local.values()}) == len(local), "duplicate-local-ref", 4)
        self.check_inputs()
        return {"github_sha": github, "targets": {**({"github": {"sha": github, "blocker": None}} if self.config["github"] else {}), **local}}

    def ancestor(self, source, old):
        try:
            return GitEvidence(Git(source.repo)).ancestor(old, source.tip)
        except (PairError, TGitError):
            # A full remote bundle lacking the old object cannot prove a fast-forward.
            return False

    def staging_ref(self, op_id):
        return "refs/task-runner/sync-base/" + hashlib.sha256(op_id.encode("utf-8")).hexdigest()[:32]

    def stage(self, source, key, op_id):
        self.check_inputs()
        repo = source.repo if key == "github" else Path(key)
        ref = self.staging_ref(op_id)
        code, out = self._git(repo, "show-ref", "--verify", "--hash", ref, allowed=(0, 1, 128))
        if code == 0:
            require(out.strip() == source.tip, "staging-ref-conflict", 4)
        elif key == "github":
            self._git(repo, "update-ref", ref, source.tip, "0" * 40)
        else:
            self._git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--",
                      str(source.repo), f"{self.ref}:{ref}")
        require(self._head(repo, ref) == source.tip, "staging-tip-mismatch", 4)

    def write(self, source, key, old, op_id):
        self.check_inputs()
        source.assert_fresh()
        require(self.ancestor(source, old), "not-fast-forward", 4)
        if key == "github":
            require(self.api.ref_sha(self.config["branch"]) == old, "github-target-drift", 4)
            self._git(source.repo, "remote", "add", "mirror", self.github_url)
            _, url = self._git(source.repo, "remote", "get-url", "--push", "--all", "mirror")
            require(url.splitlines() == [self.github_url], "github-push-destination-unproven", 4)
            # The existing exact lease is a CAS, not permission to rewrite:
            # old is proven ancestor and the server must still be exactly old.
            self._git(source.repo, *github_push_args("mirror", self.config["branch"], old, source.tip))
        else:
            row = self.local(key)
            require(row["sha"] == old and not row["blocker"], "local-target-drift-or-blocked", 4)
            require(self._head(key, self.staging_ref(op_id)) == source.tip, "staging-tip-mismatch", 4)
            self._git(key, "update-ref", "--no-deref", self.ref, source.tip, old)


def fresh_op_id():
    return "sync-base-" + secrets.token_hex(6)


def attempted(result):
    if int(result.get("write_attempts") or 0) > 0:
        return True
    return any(isinstance(row, dict) and row.get("attempted") is True
               for row in (result.get("steps") or {}).values())


def next_actions(result, *, config_path, op_id, state_dir, plan_sha256=None):
    """One executable continuation for this receipt.

    A persisted blocked plan can be neither planned again nor applied under its
    op-id, so replanning always carries a new --op-id and --plan. A partial or
    unknown write keeps the original op-id and digest: only readback settles it.
    """
    followup = {"config": config_path, "op_id": op_id,
                "state_dir": str(state_directory(state_dir))}
    error = result.get("error") or {}
    details = error.get("details") or {}
    code = error.get("code")
    pin = result.get("plan_sha256") or details.get("plan_sha256") or plan_sha256
    blocked_plan = bool(result.get("planned")) and not result.get("ok")
    if blocked_plan or code in ("plan-blocked", "operation-already-planned",
                                "operation-request-conflict"):
        action = {"kind": "replan", "command": "t-git sync-base",
                  "reason": code or "blocked-plan-persisted",
                  "instruction": ("Resolve the reported blocker, then plan again "
                                  "with this new --op-id (--plan); the blocked plan "
                                  "cannot be applied."),
                  "required_input": "a fresh signed first-import source-job-id",
                  "args": {"config": config_path, "op_id": fresh_op_id(),
                           "state_dir": followup["state_dir"], "plan": True}}
        if pin:
            action["superseded_plan_sha256"] = pin
        actions = [action]
        if code == "operation-already-planned" and pin:
            actions.append({"kind": "apply", "command": "t-git sync-base",
                            "reason": "existing-plan",
                            "instruction": ("Only if that existing plan has no "
                                            "blocker; an attempted write is "
                                            "readback-only."),
                            "required_input": ("a fresh signed first-import "
                                               "source-job-id started after that plan"),
                            "args": {**followup, "plan_sha256": pin}})
        return actions
    if result.get("ok"):
        return [{"kind": "apply", "command": "t-git sync-base",
                 "required_input": ("a fresh signed first-import source-job-id "
                                    "started after the plan"),
                 "args": {**followup, "plan_sha256": pin}}] if result.get("planned") else []
    if attempted(result):
        return [{"kind": "resume", "command": "t-git sync-base",
                 "reason": code or result.get("outcome"),
                 "required_input": ("fresh signed first-import source-job-id; "
                                    "never replay an attempted write"),
                 "args": {**followup, "plan_sha256": pin}}] if pin else []
    if pin:
        return [{"kind": "replan", "command": "t-git sync-base",
                 "reason": code or result.get("outcome"),
                 "instruction": ("Resolve the reported blocker, then plan again "
                                 "with this new --op-id (--plan)."),
                 "required_input": "a fresh signed first-import source-job-id",
                 "args": {"config": config_path, "op_id": fresh_op_id(),
                          "state_dir": followup["state_dir"], "plan": True},
                 "superseded_plan_sha256": pin}]
    return [{"kind": "input", "command": "t-git sync-base",
             "reason": code or result.get("outcome"),
             "instruction": "Fix the reported input; this op-id has no stored plan yet.",
             "args": {**followup, "plan": True}}]


def run_sync(config_path, *, op_id, state_dir, plan_sha256, plan_only, source_job_id, runner):
    try:
        require(isinstance(op_id, str) and validate_op_id(op_id) == op_id, "stable-op-id-required")
        require(not plan_only or plan_sha256 is None, "plan-and-apply-conflict")
        c, binding = load_config(config_path)
        require(plan_only or c["first_import"].get("provenance", "live") == "live", "fixture-publication-refused")
        adapter = Adapter(config_path, c, binding, runner)
        journal = state_directory(state_dir)
        for p in [c["anchor_repo"], *c["local_repos"], c["first_import"]["queue"], c["first_import"]["shared"]]:
            root = Path(p).resolve()
            require(not journal.is_relative_to(root) and not root.is_relative_to(journal), "state-dir-protected")
        store = StateStore(journal)
        cached = store.get_operation(op_id)
        if not plan_only and cached and cached.get("status") == "completed":
            result = sync(adapter=adapter, source=None, store=store, op_id=op_id, plan_only=False, plan_sha256=plan_sha256)
        else:
            journal.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="sync-base-", dir=journal) as tmp:
                source = acquire(c, source_job_id, Path(tmp))
                result = sync(adapter=adapter, source=source, store=store, op_id=op_id, plan_only=plan_only, plan_sha256=plan_sha256)
    except (SyncError, TGitError, TGitlabError, OSError) as error:
        result = {"ok": False, "exit_code": getattr(error, "exit_code", 3), "outcome": "blocked",
                  "error": {"code": getattr(error, "code", "sync-base-unavailable"),
                            "details": getattr(error, "details", {}) or {}}}
    actions = next_actions(result, config_path=config_path, op_id=op_id,
                           state_dir=state_dir, plan_sha256=plan_sha256)
    result.update(schema=SCHEMA, command="sync-base", op_id=op_id, next_actions=actions)
    return result, result["exit_code"]
