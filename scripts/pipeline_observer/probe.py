#!/usr/bin/env python3
"""Lenovo-side read-only pipeline probe for one MR and one expected SHA.

Runs on the GitLab-reachable side as the single command of a signed job.
It reuses the strict :mod:`gate` read (current-SHA gate plus trace
classification) and binds the result to the canonical MR URL and the one
expected source SHA. Nothing here mutates anything: no retry, no rebase,
no MR change. Every GitLab read is a GET through the injected callable.

Live reads use the t-gitlab transport (Lenovo ``dp glab api`` via
``scripts/t_gitlab/gitlab_client.py``): no gitlab-mr-flow checkout, no
--client-dir, no flow-dir. The retired --client-dir flag fails closed
with usage guidance pointing at ``t-gitlab pipeline-verify``. The probe
driver is pinned through the installed skill dir on Lenovo
(``--lenovo-skill-dir`` in ``request.py``), never selected by a
caller-supplied dir, and the required-check profile bytes are pinned by
``--profile-sha256`` before the gate reads them.

Exit codes: 0 means verified ``passed`` for the expected SHA, 1 means
any other receipt, 2 means usage, a bad profile, or a profile-digest
mismatch (the staged bytes are not what Dell pinned).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

try:
    from gate import GateInputError, canonical_url, load_profile, observe
except ImportError:  # package-style invocation from the repo root
    from pipeline_observer.gate import (  # type: ignore[no-redef]
        GateInputError, canonical_url, load_profile, observe,
    )

SCHEMA = "pipeline-observer-probe/1"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def classify_trace(trace: str | None, job_name: str) -> dict[str, Any]:
    """Classify one failed-job trace without storing log text."""
    if not isinstance(trace, str) or not trace.strip():
        return {"log_available": False, "kind": "unknown-log",
                "test": None, "error": None, "built_in_repeats": False}
    lines = trace.strip().splitlines()
    first_fail = next((ln.strip()[:200] for ln in lines
                       if "FAIL" in ln or "Error" in ln or "error" in ln),
                      lines[0].strip()[:200])
    lowered = trace.lower()
    infra_markers = ("connection refused", "timeout", "tls", "dns",
                     "no space left", "econnreset", "502", "503")
    kind = "undetermined"
    if any(mark in lowered for mark in infra_markers):
        kind = "infrastructure"
    elif "fail" in lowered or "assert" in lowered or "expected" in lowered:
        kind = "test_failure"
    repeats = sum(1 for ln in lines if "FAIL" in ln) > 1
    return {"log_available": True, "kind": kind,
            "test": job_name or None, "error": first_fail,
            "built_in_repeats": bool(repeats)}


def probe(url: str, expected_sha: str, profile: dict[str, Any] | None,
          get: Callable[[str, str], Any],
          read_log: Callable[..., str | None]) -> dict[str, Any]:
    """Run the strict gate read and bind it to the expected MR + SHA."""
    want = (expected_sha or "").lower()
    if not SHA_RE.fullmatch(want):
        raise GateInputError("expected-sha must be 40 lowercase hex")
    canonical = canonical_url(url)
    status = observe(canonical, profile, get)
    observed = status.get("sha")
    base: dict[str, Any] = {
        "schema": SCHEMA, "read_only": True, "mr_url": canonical,
        "expected_sha": want, "observed_sha": observed,
        "status_outcome": status.get("outcome"), "status": status,
        "pipeline_id": status.get("pipeline_id"),
        "pipeline_url": status.get("pipeline_url"),
    }
    outcome = status.get("outcome")
    if not isinstance(observed, str):
        base["verdict"] = outcome if isinstance(outcome, str) else "unavailable"
        base["reason"] = status.get("reason") or f"status_{base['verdict']}"
        for key in ("missing_required_checks", "error"):
            if status.get(key) is not None:
                base[key] = status.get(key)
        return base
    if observed.lower() != want:
        base["verdict"] = "mismatch"
        base["reason"] = "sha_mismatch"
        base["error"] = ("the MR head does not equal the expected SHA; "
                         "prior pipeline evidence is invalidated")
        return base
    if outcome == "passed":
        base["verdict"] = "passed"
        base["reason"] = "gate_passed"
        return base
    base["verdict"] = outcome if isinstance(outcome, str) else "unavailable"
    base["reason"] = status.get("reason") or f"status_{base['verdict']}"
    for key in ("failed_job", "missing_required_checks", "error"):
        if status.get(key) is not None:
            base[key] = status.get(key)
    failed = status.get("failed_job") or {}
    # A diagnosis is attached only when a concrete failed job is pinned.
    # Waiting states (pending) and missing checks carry no diagnosis:
    # there is nothing to diagnose yet, and "stop" would misdirect
    # the operator away from waiting or re-probing.
    if isinstance(failed, dict) and failed.get("id") is not None:
        project = failed.get("project") or status.get("project")
        trace = None
        try:
            if project is not None:
                host = canonical.split("/")[2]
                trace = read_log(host, project, failed.get("id"))
        except Exception:
            trace = None
        signature = classify_trace(
            trace if isinstance(trace, str) else None,
            str(failed.get("name", "")))
        base["diagnosis"] = {
            "log_available": signature["log_available"],
            "cause": signature["kind"],
            "test": signature["test"],
            "error": signature["error"],
            "built_in_repeats": signature["built_in_repeats"],
            "decision": "stop",
            "decision_reason": ("log_unavailable"
                                if not signature["log_available"]
                                else "diagnose_first"),
        }
    if base["verdict"] == "passed":  # defensive: only the gate passes
        base["verdict"] = "unavailable"
        base["reason"] = "unexpected_gate_outcome"
    return base


def load_live_client() -> tuple[Callable, Callable]:
    """Return (api_get, live_read_log) via the t-gitlab transport.

    Offline tests may set ``PIPELINE_OBSERVER_FIXTURE_JSON`` to a fixture
    file; the fixture answers replace live reads. Production never sets
    this variable and always uses the t-gitlab transport.
    """
    import os

    fixture_path = os.environ.get("PIPELINE_OBSERVER_FIXTURE_JSON")
    if fixture_path:
        import json as _json

        def _fixture():
            with open(fixture_path, encoding="utf-8") as handle:
                return _json.load(handle)

        class _FixtureUnavailable(Exception):
            pass

        def _api_get(host: str, path: str):
            fx = _fixture()
            bare = path.split("?")[0]
            if "/merge_requests/" in bare and bare.endswith("/pipelines"):
                return list(fx.get("pipelines", []))
            if "/merge_requests/" in bare and "/pipelines" not in bare:
                return {"sha": fx["mr_sha"], "web_url": fx["mr_url"]}
            if bare.endswith("/jobs"):
                pid = bare.split("/pipelines/")[1].split("/")[0]
                jobs = fx.get("jobs") or {}
                return list(jobs.get(str(pid), []))
            if bare.endswith("/bridges"):
                pid = bare.split("/pipelines/")[1].split("/")[0]
                bridges = fx.get("bridges") or {}
                return list(bridges.get(str(pid), []))
            if "/pipelines/" in bare:
                pid = bare.rsplit("/", 1)[1]
                details = fx.get("details") or {}
                child = fx.get("child_details") or {}
                if str(pid) in details:
                    return dict(details[str(pid)])
                if str(pid) in child:
                    return dict(child[str(pid)])
                raise _FixtureUnavailable(f"unknown pipeline in fixture: {pid}")
            raise _FixtureUnavailable(f"unknown fixture endpoint: {path}")

        def _live_read_log(host: str, project: str, job_id) -> str | None:
            fx = _fixture()
            return (fx.get("traces") or {}).get(str(job_id))

        def _api_get_wrapped(host: str, path: str):
            try:
                return _api_get(host, path)
            except _FixtureUnavailable as error:
                raise GateInputError(str(error)) from error

        return _api_get_wrapped, _live_read_log
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from t_gitlab.gitlab_client import GitLabClient  # type: ignore[import-not-found]
    except Exception as error:
        raise GateInputError(
            "live GitLab client unavailable: t-gitlab transport failed to load; "
            "use `t-gitlab pipeline-verify --url <MR_URL> --expected-sha <SHA> "
            "--profile-file <PROFILE_JSON>` on Lenovo instead"
        ) from error
    client = GitLabClient()

    def _api_get(host: str, path: str):
        try:
            return client.get(host, path)
        except Exception as error:
            from t_gitlab.models import TGitlabError  # type: ignore[import-not-found]

            if isinstance(error, TGitlabError):
                raise GateInputError(f"GitLab read failed: {error.code}") from error
            raise

    def _live_read_log(host: str, project: str, job_id) -> str | None:
        try:
            return client.get_text(host, f"/projects/{project}/jobs/{int(job_id)}/trace")
        except Exception:
            return None

    return _api_get, _live_read_log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="probe.py", description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--profile-sha256", default=None,
                        help="pinned SHA-256 of the exact profile bytes; "
                             "the file is refused when its bytes differ")
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--client-dir", type=Path, default=None,
                        help="retired: gitlab-mr-flow client dir is no longer used; "
                             "live reads use the t-gitlab transport")
    parser.add_argument("--receipt-out", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.client_dir is not None:
        parser.error("--client-dir is retired: remove it; live reads use the t-gitlab "
                     "transport (`t-gitlab pipeline-verify --url <MR_URL> "
                     "--expected-sha <SHA> --profile-file <PROFILE_JSON>`)")
    if args.profile_sha256 is not None:
        want = str(args.profile_sha256).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", want):
            parser.error("--profile-sha256 must be 64 lowercase hex")
        try:
            raw_profile = args.profile.read_bytes()
        except OSError as error:
            parser.error(f"--profile is unreadable: {error}")
        if hashlib.sha256(raw_profile).hexdigest() != want:
            parser.error("profile bytes differ from the pinned --profile-sha256; "
                         "stage the exact profile before probing")
    try:
        api_get, live_read_log = load_live_client()
    except GateInputError as error:
        parser.error(str(error))
    try:
        profile = load_profile(args.profile)
    except GateInputError as error:
        parser.error(str(error))
    try:
        receipt = probe(args.url, args.expected_sha, profile,
                        get=api_get, read_log=live_read_log)
    except GateInputError as error:
        parser.error(str(error))
    text = json.dumps(receipt, ensure_ascii=False, indent=2)
    print(text)
    if args.receipt_out is not None:
        args.receipt_out.parent.mkdir(parents=True, exist_ok=True)
        args.receipt_out.write_text(text + "\n", encoding="utf-8")
    return 0 if receipt.get("verdict") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
