"""Bind a restart ticket to the existing signed rollout job/result/release."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys

from operator_config import Refused, need

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "lan_bridge"))
import lan_bridge as bridge
import desktop_worker
from job_claim import claim_matches

TOKEN = re.compile(r"[0-9a-f]{32}")
PREFIX = 'powershell.exe -NoProfile -NonInteractive -Command "& '
HOST = "two-host-rollout-host/1"
DUAL = "two-host-dual-host/1"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def command_matches(command, checkout, target, token, mode):
    if not isinstance(command, str) or not command.startswith(PREFIX) or not command.endswith('"'):
        return False
    body = command[len(PREFIX):-1]
    parts = [s.replace("''", "'") for s in re.findall(r"'((?:[^']|'')*)'", body)]
    if " ".join("'" + s.replace("'", "''") + "'" for s in parts) != body:
        return False
    if len(parts) < 2 or (len(parts) - 2) % 2:
        return False
    pairs = list(zip(parts[2::2], parts[3::2]))
    flags = dict(pairs)
    script = "apply-dual-host.mjs" if mode == "dual" else "apply-host.mjs"
    return (len(flags) == len(pairs)
            and Path(parts[1]) == checkout / "scripts" / "two_host_rollout" / script
            and Path(flags.get("--checkout", "")) == checkout
            and flags.get("--target-sha") == target and flags.get("--is-latest") == "true"
            and flags.get("--host-label") == "lenovo" and flags.get("--worker-handoff") == token)


def key_for(config):
    return bridge.load_key(config["keyFile"], config["keyFormat"], config["queueDir"])


def signed(queue, key, job_id, kind, directory):
    raw = bridge.read(str(queue / directory), job_id)
    return bridge.open_envelope(raw, key, kind, job_id), raw


def claim_for(queue, key, job_id, job_digest):
    claim, _ = signed(queue, key, job_id, "claim", "claims")
    need(claim_matches(claim, job_id=job_id, job_envelope_sha256=job_digest), "rollout-claim-unverified")
    need(isinstance(claim.get("resources"), list), "rollout-claim-unverified")
    return claim


def find_job(configs, checkout, target, token, mode):
    """Find exactly one still-owned job with the nonce in its canonical command."""
    matches = []
    for name, config in configs.items():
        queue, key = Path(config["queueDir"]), key_for(config)
        need((queue / "jobs").is_dir() and (queue / "results").is_dir(), "rollout-queue-unavailable")
        claims = queue / "claims"
        try:
            entries = list(claims.iterdir())
        except FileNotFoundError:
            entries = []
        for path in entries:
            job_id = path.stem
            if path.suffix != ".json" or not TOKEN.fullmatch(job_id):
                continue
            if (queue / "results" / path.name).exists():
                continue
            try:
                job, raw = signed(queue, key, job_id, "job", "jobs")
            except bridge.BridgeError:
                continue
            if not command_matches(job.get("command"), checkout, target, token, mode):
                continue
            need(Path(job.get("working_directory", "")) == checkout
                 and Path(job.get("expected_working_directory", "")) == checkout,
                 "rollout-job-target-unverified")
            job_digest = digest(raw)
            claim = claim_for(queue, key, job_id, job_digest)
            # A matching pending claim alone is not evidence of this execution.
            start, _ = signed(queue, key, job_id, "start", "starts")
            need(start.get("schema") == "lenovo-job-start/1"
                 and all(start.get(k) == claim[k] for k in ("generation", "owner", "resources", "job_envelope_sha256"))
                 and type(start.get("child_pid")) is int and start["child_pid"] > 0,
                 "rollout-start-unverified")
            matches.append({"queue": name, "jobId": job_id, "jobDigest": job_digest,
                            "generation": claim["generation"]})
    need(len(matches) == 1, "rollout-job-missing-or-ambiguous")
    return matches[0]


def successful_receipt(payload, ticket):
    if (payload.get("status") not in ("completed", "ok") or type(payload.get("exit_code")) is not int
            or payload["exit_code"] != 0 or payload.get("timed_out") is not False
            or payload.get("output_truncated") is not False):
        return False
    try:
        outer = json.loads(payload["stdout"])
        host = outer["taskRunner"] if ticket["mode"] == "dual" else outer
        evidence = outer["workerHandoff"]
        target = ticket["targetSha"]
        shortcuts = evidence["shortcuts"]
        names = [name for key in ("created", "updated", "unchanged") for name in shortcuts[key]]
        return (outer["schema"] == (DUAL if ticket["mode"] == "dual" else HOST)
                and outer["verdict"] in ("updated", "already-current")
                and outer["host"] == "lenovo" and outer["isLatest"] is True
                and host["schema"] == HOST and host["verdict"] in ("updated", "already-current")
                and host["head"] == host["targetSha"] == host["originMain"] == target
                and host["branch"] == "main" and host["clean"] is True
                and host["skills"]["state"] == "current"
                and Path(host["checkout"]) == Path(ticket["checkout"])
                and (ticket["mode"] != "dual" or outer["pat"]["ok"] is True)
                and evidence["schema"] == "lenovo-worker-handoff/1" and evidence["state"] == "scheduled"
                and evidence["token"] == ticket["token"] and evidence["jobId"] == ticket["job"]["jobId"]
                and evidence["targetSha"] == target and evidence["marker"]["head"] == target
                and evidence["marker"]["state"] == "verified"
                and Path(evidence["marker"]["checkout"]) == Path(ticket["checkout"])
                and Path(evidence["marker"]["path"]) == Path(ticket["marker"])
                and shortcuts["schema"] == "lenovo-worker-shortcuts/1" and shortcuts["state"] == "verified"
                and sorted(names) == sorted(desktop_worker.ENTRIES)
                and evidence["restart"]["state"] == "scheduled"
                and evidence["restart"]["taskName"] == "task-runner-worker-restart-" + ticket["token"]
                and evidence["restart"]["notBefore"] == ticket["notBefore"]
                and evidence["restart"]["expiresAt"] == ticket["expiresAt"])
    except (KeyError, TypeError, ValueError):
        return False


def settled(ticket, configs):
    """True only after the immutable green result AND its release are visible."""
    binding = ticket["job"]
    c = configs[binding["queue"]]
    queue, key = Path(c["queueDir"]), key_for(c)
    job_id = binding["jobId"]
    job, raw = signed(queue, key, job_id, "job", "jobs")
    need(digest(raw) == binding["jobDigest"] and command_matches(job.get("command"),
         Path(ticket["checkout"]), ticket["targetSha"], ticket["token"], ticket["mode"]), "rollout-job-changed")
    claim = claim_for(queue, key, job_id, binding["jobDigest"])
    need(claim["generation"] == binding["generation"], "rollout-claim-changed")
    try:
        result, result_raw = signed(queue, key, job_id, "result", "results")
    except bridge.JobNotFoundError:
        return False
    need(successful_receipt(result, ticket), "rollout-result-not-green")
    try:
        release, _ = signed(queue, key, job_id, "release", "releases")
    except bridge.JobNotFoundError:
        return False
    need(release.get("schema") == "lenovo-job-release/1"
         and all(release.get(k) == claim[k] for k in ("generation", "owner", "resources", "job_envelope_sha256"))
         and release.get("result_envelope_sha256") == digest(result_raw), "rollout-release-unverified")
    return True
