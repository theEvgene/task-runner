"""Dell-owned bounded CI observation loop; each Lenovo job reads once."""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone

from . import SCHEMA_VERSION
from .bridge_route import check_operation_route, public_result, route_fields
from .models import EXIT_BLOCKED, EXIT_INVALID, EXIT_OK, EXIT_UNKNOWN, TGitlabError, build_next_actions
from .state import compute_op_request_digest, operation_matches_request

PENDING = {"absent", "pending"}
OUTCOMES = PENDING | {"passed", "failed", "head_drift", "unknown"}
# A child in one of these states cannot yield a new observation by re-fetching,
# so resume consumes one parent attempt instead of looping on the same child.
TERMINAL_CHILD = {"worker_timeout", "worker_failure", "truncated", "unknown_status", "refused"}
# Only a timeout keeps the pending child for original-ID recovery.
TIMEOUT_ERRORS = {"bridge_fetch_timeout"}


def _child_id(op_id, index):
    return "ci-observe-" + hashlib.sha256(f"{op_id}:{index}".encode()).hexdigest()[:48]


def _identity(receipt, params):
    outcome = receipt.get("outcome")
    pipeline = receipt.get("pipeline")
    expected = params["expected_sha"]
    return (
        receipt.get("command") == "ci-wait"
        and receipt.get("mr_url") == params["url"]
        and receipt.get("expected_sha") == expected
        and outcome in OUTCOMES
        and (outcome in {"unknown", "head_drift"} or receipt.get("observed_head_sha") == expected)
        and (outcome not in {"passed", "pending", "failed"} or (
            isinstance(pipeline, dict) and pipeline.get("sha") == expected
            and type(pipeline.get("id")) is int and pipeline["id"] > 0
        ))
        and (outcome != "passed" or (receipt.get("ok") is True
             and pipeline.get("status") == "success"))
    )


def monitor_bridge_ci(*, params, cfg, store, op_id, run_once,
                      sleep=time.sleep, clock=time.time):
    """Persist the original budget and child identity before publishing each read.

    The caller holds only its operation lock while sleeping; the signed worker
    has already returned. A recovered receipt is consumed exactly once.
    """
    maximum = params.get("max_polls", 1)
    interval = params.get("interval_seconds", 10)
    if type(maximum) is not int or not 1 <= maximum <= 60 or not 0 <= interval <= 60:
        raise TGitlabError("invalid_monitor_options", "Invalid CI polling bounds", exit_code=EXIT_INVALID)
    with store.operation_lock(op_id):
        record = store.get_operation(op_id)
        check_operation_route(record, cfg)
        if record and (record.get("mode") != "bridge" or not operation_matches_request(record, "ci-wait", params)):
            raise TGitlabError("op_id_request_mismatch", "CI operation has different input", exit_code=EXIT_INVALID)
        monitor = dict((record or {}).get("ci_monitor") or {})
        if monitor.get("finished"):
            return public_result({**record["result"], "resumed": True, "historical_receipt": True}, cfg), record["exit_code"]
        if not monitor:
            monitor = {"used": 0, "pending_child": None, "job_ids": [], "next_at": None}
        store.upsert_operation(op_id, {
            "command": "ci-wait", "params": params, "mode": "bridge", **route_fields(cfg),
            "request_digest": compute_op_request_digest("ci-wait", params),
            "status": "in_progress", "ci_monitor": monitor,
        })
        last = (record or {}).get("last_ci_observation")

        def save(result, code, *, finished, transport):
            monitor["finished"] = finished
            payload = {**result, "op_id": op_id,
                       "job_id": monitor["job_ids"][-1] if monitor["job_ids"] else None,
                       "polls": {"used": monitor["used"], "max": maximum, "interval_seconds": interval},
                       "transport": transport, "last_ci_observation": last}
            if not finished:
                payload["next_actions"] = build_next_actions([{
                    "kind": "resume", "command": f"t-gitlab resume --op-id {op_id}",
                    "reason": "Recover the original signed observation and remaining poll budget",
                    "args": {"op_id": op_id},
                }])
            payload = public_result(payload, cfg)
            store.upsert_operation(op_id, {
                "ci_monitor": monitor, "last_ci_observation": last, "transport": transport,
                "job_id": payload["job_id"], "exit_code": code, "result": payload,
                "status": "completed" if code == EXIT_OK else ("blocked" if finished and code == EXIT_BLOCKED else "unknown"),
                "result_summary": {"ok": code == EXIT_OK, "exit_code": code},
            })
            return payload, code

        def note_job(child):
            job_id = (child or {}).get("job_id")
            if job_id and job_id not in monitor["job_ids"]:
                monitor["job_ids"].append(job_id)
            return job_id

        def interrupted(reason, detail, job_id, status="unknown"):
            base = {"schema": SCHEMA_VERSION, "command": "ci-wait", "mr_url": params["url"],
                    "expected_sha": params["expected_sha"], "outcome": (last or {}).get("outcome", "unknown"),
                    "observed_head_sha": (last or {}).get("observed_head_sha"),
                    "pipeline": (last or {}).get("pipeline"), "ok": False,
                    "reason": reason, "failed_jobs": [], "next_actions": []}
            return save(base, EXIT_UNKNOWN, finished=monitor["used"] >= maximum,
                        transport={"status": status, "reason": reason, "job_id": job_id, "details": detail,
                                   "signed_jobs": len(monitor["job_ids"])})

        def consume_attempt():
            monitor["used"] += 1
            monitor["pending_child"] = None
            monitor["next_at"] = clock() + interval

        def observation_record(receipt, job_id):
            """Parent-facing observation carries no child poll budget or child actions."""
            return {"observed_at": receipt.get("observed_at") or
                                  datetime.fromtimestamp(clock(), timezone.utc).isoformat(),
                    "observed_head_sha": receipt.get("observed_head_sha"),
                    "outcome": receipt.get("outcome"), "pipeline": receipt.get("pipeline"),
                    "failed_jobs": receipt.get("failed_jobs") or [],
                    "job_diagnostics": receipt.get("job_diagnostics") or {},
                    "observation_job_id": job_id}

        while monitor["used"] < maximum:
            if not monitor["pending_child"]:
                if monitor["next_at"] is not None:
                    delay = max(0, min(interval, monitor["next_at"] - clock()))
                    if delay:
                        sleep(delay)
                monitor["pending_child"] = _child_id(op_id, monitor["used"] + 1)
                store.upsert_operation(op_id, {"ci_monitor": monitor})
            child_id = monitor["pending_child"]
            one = {**params, "max_polls": 1, "interval_seconds": 0}
            child = store.get_operation(child_id)
            try:
                # The generic signed transport already reserves/publishes the job
                # atomically and re-fetches its original ID on timeout.
                if child and isinstance(child.get("result"), dict):
                    check_operation_route(child, cfg)
                    if not operation_matches_request(child, "ci-wait", one):
                        raise TGitlabError("op_id_request_mismatch", "Saved observation input changed", exit_code=EXIT_INVALID)
                    receipt = child["result"]
                    code = (child.get("result_summary") or {}).get("exit_code")
                else:
                    receipt, code = run_once(command="ci-wait", params=one, cfg=cfg, store=store, op_id=child_id)
            except TGitlabError as exc:
                child = store.get_operation(child_id)
                job_id = note_job(child)
                # A terminal child consumes this attempt, but is not a CI failure.
                if child and child.get("status") == "failed":
                    consume_attempt()
                    return interrupted(exc.code, exc.details or {}, job_id, status="worker_error")
                if exc.code in TERMINAL_CHILD:
                    consume_attempt()
                    return interrupted(exc.code, exc.details or {}, job_id, status="confirmed")
                if exc.code in TIMEOUT_ERRORS:
                    # Transient: keep pending_child so resume re-reads this original job ID.
                    return interrupted(exc.code, exc.details or {}, job_id)
                # Any other transport error is bounded by the parent budget.
                consume_attempt()
                return interrupted(exc.code, exc.details or {}, job_id)
            job_id = note_job(store.get_operation(child_id))
            if not _identity(receipt, params) or (receipt.get("outcome") == "passed" and code != EXIT_OK):
                if (receipt.get("command") == "ci-wait" and receipt.get("ok") is False
                        and receipt.get("error")):
                    consume_attempt()
                    return interrupted("ci_observation_failed", receipt["error"], job_id, status="confirmed")
                consume_attempt()
                return interrupted("ci_observation_unverified", {}, job_id)
            consume_attempt()
            observation = observation_record(receipt, job_id)
            if receipt["outcome"] != "unknown":
                last = observation
            terminal = receipt["outcome"] not in PENDING or monitor["used"] == maximum
            if terminal:
                actual = EXIT_OK if receipt["outcome"] == "passed" else (
                    EXIT_BLOCKED if receipt["outcome"] in {"failed", "head_drift"} else EXIT_UNKNOWN)
                return save({**receipt, "observed_at": observation["observed_at"], "ok": actual == EXIT_OK},
                            actual, finished=True,
                            transport={"status": "confirmed", "job_id": job_id,
                                       "signed_jobs": len(monitor["job_ids"])})
            # For nonterminal receipts, commit the observation and clear its child atomically.
            store.upsert_operation(op_id, {"ci_monitor": monitor, "last_ci_observation": last, "job_id": job_id})
        # Defensive recovery of an exhausted monitor.
        if last is None:
            return interrupted("ci_observation_unverified", {}, None)
        code = EXIT_OK if last["outcome"] == "passed" else (
            EXIT_BLOCKED if last["outcome"] in {"failed", "head_drift"} else EXIT_UNKNOWN)
        return save({**last, "schema": SCHEMA_VERSION, "command": "ci-wait", "mr_url": params["url"],
                     "expected_sha": params["expected_sha"], "ok": code == EXIT_OK}, code, finished=True,
                    transport={"status": "confirmed", "job_id": last.get("observation_job_id"),
                               "signed_jobs": len(monitor["job_ids"])})
