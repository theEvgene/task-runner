"""Lightweight offline agent evals (practice 13, not part of CI).

Each scenario starts from a fresh temporary directory, drives the same core
entry points the agent uses, and asserts the observable outcome. Metrics are
comparable across runs: scenario success, CLI calls made, controlled errors,
and recovery. No network, queue, credential, or live host is touched.
"""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION
from . import compare as compare_cmd
from . import deps as deps_cmd
from . import deliver as deliver_cmd
from .errors import TGitError

EVAL_SCHEMA = "t-git-eval/1"
_GH_HEAD = "a" * 40
_GL_HEAD = "b" * 40
_PR = "https://github.example/owner/app/pull/1"
_MR = "https://gitlab.example/group/app/-/merge_requests/2"
_PATCH = "@@ -1 +1 @@\n-old\n+new\n"
_GH_PATCH = "diff --git a/x b/x\nindex 1111111..2222222 100644\n--- a/x\n+++ b/x\n" + _PATCH


class _Runner:
    def __init__(self, *, gitlab_head: str = _GL_HEAD, patch: str = _PATCH):
        self.gitlab_head = gitlab_head
        self.patch = patch
        self.calls = 0

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        argv = [str(item) for item in argv]
        self.calls += 1
        if argv[0] == "gh":
            if argv[1:3] == ["pr", "view"]:
                return 0, json.dumps({
                    "url": _PR, "number": 1, "state": "OPEN", "isDraft": False,
                    "title": "mirror", "headRefName": "feature",
                    "headRefOid": _GH_HEAD, "baseRefName": "main",
                    "baseRefOid": "c" * 40,
                    "commits": [{"oid": _GH_HEAD, "messageHeadline": "change"}],
                    "statusCheckRollup": [], "mergeStateStatus": "CLEAN"}), ""
            if argv[1:3] == ["repo", "view"]:
                return 0, json.dumps({
                    "url": "https://github.example/owner/app",
                    "visibility": "private", "nameWithOwner": "owner/app"}), ""
            return 0, _GH_PATCH, ""
        if any(str(item).endswith("t-gitlab.py") for item in argv):
            command = argv[2]
            if command == "overview":
                return 0, json.dumps({"mr": {
                    "state": "opened", "draft": False, "sha": self.gitlab_head,
                    "source_branch": "feature", "target_branch": "main",
                    "title": "mirror"}, "pipeline": {
                    "id": 1, "sha": self.gitlab_head, "status": "success"}}), ""
            if command == "diff":
                return 0, json.dumps({
                    "mr_url": _MR,
                    "sha": self.gitlab_head,
                    "diff_refs": {"base_sha": "d" * 40, "start_sha": "d" * 40,
                                  "head_sha": self.gitlab_head},
                    "completeness": {"comprehensive": True, "pinned": True},
                    "chunks": {"handle": "diff-eval", "total_chunks": 1}}), ""
            if command == "read-chunk":
                return 0, json.dumps({
                    "handle": "diff-eval", "kind": "diff", "chunk": 1,
                    "total_chunks": 1, "has_more": False,
                    "metadata": {"mr_url": _MR, "sha": self.gitlab_head,
                                 "diff_refs": {"base_sha": "d" * 40,
                                               "start_sha": "d" * 40,
                                               "head_sha": self.gitlab_head},
                                 "pinned": True},
                    "data": [
                        {"old_path": "x", "new_path": "x",
                         "a_mode": "100644", "b_mode": "100644",
                         "diff": self.patch}]}), ""
        return 1, "", "unexpected"

    def raw(self, argv: list[str]) -> tuple[int, bytes, bytes]:
        code, out, err = self(argv)
        return code, out.encode("utf-8"), err.encode("utf-8")


def _scenario(name: str, runner: _Runner, action, *, expect: int = 0) -> dict[str, Any]:
    try:
        code, calls = action()
    except TGitError as error:
        return {"name": name, "ok": error.exit_code == expect, "exit": error.exit_code,
                "error": error.code, "calls": runner.calls}
    return {"name": name, "ok": code == expect, "exit": code, "calls": calls}


def _compare_case(head: str, patch: str) -> tuple[int, int]:
    runner = _Runner(gitlab_head=head, patch=patch)
    with tempfile.TemporaryDirectory() as tmp:
        mapping = Path(tmp) / "mapping.json"
        mapping.write_text(json.dumps({
            "version": "mirror-mapping/1",
            "mirrors": {"gitlab.example/group/app": "owner/app"},
        }), encoding="utf-8")
        _, code = compare_cmd.compare(
            gitlab_url=_MR, github_url=_PR, mapping_file=mapping,
            runner=runner, scripts_dir=Path(__file__).resolve().parents[1])
    return code, runner.calls


def _deps_plan_case() -> tuple[int, int]:
    runner = _Runner()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        worktree = root / "wt"
        cache = root / "cache"
        worktree.mkdir()
        cache.mkdir()
        (worktree / "package.json").write_text("{}", encoding="utf-8")
        (worktree / "package-lock.json").write_text("{}", encoding="utf-8")
        config = root / "deps.json"
        config.write_text(json.dumps({
            "schema": "t-git-deps-config/1", "worktree": str(worktree),
            "cache_dir": str(cache), "scratch_root": str(root),
            "receipt": str(root / "receipt.json"),
            "lenovo": {"python": "C:/l/python.exe", "driver_dir": "C:/l/scripts",
                       "npm_cache": "C:/l/npm", "shared": "//h/share",
                       "queue": "//h/share/q", "key_file": "C:/k"},
        }), encoding="utf-8")
        payload, code = deps_cmd.restore(config, runner=runner, plan=True)
    return (0 if payload.get("planned") and runner.calls == 0 else max(code, 1),
            runner.calls)


def _deliver_refusal_case() -> tuple[int, int]:
    runner = _Runner()
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "deliver.json"
        config.write_text(json.dumps({
            "schema": "t-git-deliver-config/1", "intent": "branch",
            "worktree": tmp, "branch": "feature", "target_branch": "main",
            "base": "a" * 40, "host": "gitlab.example", "project": "group/app",
            "shared": tmp, "queue": tmp, "key_file": str(Path(tmp) / "k"),
            "dialect": "powershell", "lenovo_skill_dir": tmp,
            "lenovo_python": "C:/l/python.exe", "lenovo_checkout": "C:/l/repo",
            "lenovo_worktree": "C:/l/wt", "receipt_dir": tmp,
            "authorize": ["import"], "selection": {"branch": "feature"},
        }), encoding="utf-8")
        try:
            deliver_cmd.deliver(config, runner=runner)
        except TGitError as error:
            return (0 if error.code == "mutation-not-authorized" else 1,
                    runner.calls)
    return 1, runner.calls


def _run_scenarios() -> list[dict[str, Any]]:
    from .pair_evals import pair_scenarios
    from .pair_completion_evals import completion_scenarios
    from .stack_publish_evals import stack_scenarios

    return [
        _scenario("compare_exact", _Runner(gitlab_head=_GH_HEAD),
                  lambda: _compare_case(_GH_HEAD, _PATCH)),
        _scenario("compare_divergent_blocks", _Runner(),
                  lambda: _compare_case(_GL_HEAD, "@@ -1 +1 @@\n-old\n+other\n"),
                  expect=1),
        _scenario("deps_plan_no_calls", _Runner(), _deps_plan_case),
        _scenario("recovery_unauthorized_push_refused", _Runner(),
                  _deliver_refusal_case),
        *pair_scenarios(),
        *completion_scenarios(),
        *stack_scenarios(),
    ]


def _append_metrics(path: str | Path, record: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")


def _baseline(path: str) -> tuple[float | None, int | None]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, list) and data:
            data = data[-1]
        return float(data.get("successRate")), int(data.get("calls"))
    except (OSError, ValueError, TypeError, AttributeError):
        return None, None


def run_evals(*, baseline_path: str | None = None,
              metrics_out: str | None = None) -> tuple[dict[str, Any], int]:
    scenarios = _run_scenarios()
    succeeded = sum(1 for item in scenarios if item["ok"])
    calls = sum(int(item.get("calls") or 0) for item in scenarios)
    controlled_errors = sum(1 for item in scenarios if not item["ok"])
    metrics = {
        "schema": EVAL_SCHEMA,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenarios": len(scenarios),
        "succeeded": succeeded,
        "failed": len(scenarios) - succeeded,
        "calls": calls,
        "successRate": round(succeeded / len(scenarios), 4) if scenarios else 0.0,
        "controlledErrors": controlled_errors,
        "recovery": next((item["ok"] for item in scenarios
                          if "recovery" in item["name"]), None),
    }
    regression = None
    base_rate, base_calls = _baseline(baseline_path) if baseline_path else (None, None)
    if base_rate is not None and metrics["successRate"] < base_rate:
        regression = "success-rate-dropped"
    elif base_calls is not None and calls > base_calls:
        regression = "call-count-increased"
    if metrics_out:
        _append_metrics(metrics_out, metrics)
    payload = {"schema": SCHEMA_VERSION, "ok": succeeded == len(scenarios),
               "command": "eval", "scenarios": scenarios, "metrics": metrics,
               "baseline": {"successRate": base_rate, "calls": base_calls},
               "regression": regression, "next_actions": []}
    return payload, 0 if succeeded == len(scenarios) else 1
